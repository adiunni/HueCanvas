import asyncio
from pathlib import Path
import shutil
import subprocess
import numpy as np
import pytest
from fastapi.testclient import TestClient
from app.animation.cadence import FrameCadence
from app.animation.engine import Engine
from app.animation.beats import HitFlashes, clock_flash_factors, clock_gentle_factors
from app.hue.models import Settings
from app.hue.mock import MockClient
from app.events.models import Cue, Envelope, EventOptions
from app.events.effects import envelope


@pytest.mark.parametrize('fps',[20,25,50])
@pytest.mark.parametrize('mode',['beat_flash','event'])
def test_selected_stream_rate_caps_early_wakes_and_only_streams_color(monkeypatch,fps,mode):
    from app.animation import engine as module
    now=[100.];monkeypatch.setattr(module.time,'monotonic',lambda:now[0])
    async def scenario():
        engine=Engine(MockClient())
        engine.settings=Settings(stream_fps=fps,mode='static' if mode=='event' else mode,bpm_source='manual')
        if mode=='event':engine.events.options=EventOptions(enabled=True,output='entertainment')
        await engine.start()
        assert set(engine.stream.channels.values())=={'0','1'}
        count=len(engine.client.commands)
        for i in range(1,401):
            now[0]=100+i*.0025
            await engine.apply()
        assert len(engine.stream.frames)==fps+1
        assert len(engine.client.commands)==count
        assert all(id in ('2','3') and 'color' not in p for id,p in engine.client.commands)
        await engine.stop()
    asyncio.run(scenario())


def test_cadence_skips_missed_slots_and_tracks_rate_changes_without_catchup():
    cadence=FrameCadence()
    assert cadence.ready(100,50)
    cadence.sent(100,100.007,50)
    assert cadence.delay(100.007,50)==pytest.approx(.013)
    assert not cadence.ready(100.019,50)
    assert cadence.ready(100.02,50)
    cadence.sent(100.02,100.07,50)
    assert cadence.delay(100.07,50)==pytest.approx(.01)
    assert not cadence.ready(100.07,50)
    assert cadence.ready(110,50)
    cadence.sent(110,110,50)
    assert not cadence.ready(110,50)
    assert cadence.delay(110,20)==pytest.approx(.05)
    cadence.reset()
    assert cadence.ready(110,20)


def test_fast_clock_pulses_need_optin_and_keep_high_and_low_frames():
    engine=Engine(MockClient())
    engine.settings=Settings(stream_fps=50,bpm=480,bpm_source='manual')
    assert engine.fast_rate()==0
    times=np.arange(0,1,.02)
    default=[clock_flash_factors(480,t,0,2,'together')[0] for t in times]
    fast=[clock_flash_factors(480,t,0,2,'together',max_hz=10)[0] for t in times]
    assert sum(a<1 and b==1 for a,b in zip(default,default[1:]))<=3
    assert sum(a<1 and b==1 for a,b in zip(fast,fast[1:]))>=7
    assert 1 in fast and .2 in fast
    engine.settings.fast_effects=True;engine.settings.fast_max_hz=10
    assert engine.fast_rate()==10
    engine.settings.stream_fps=20
    assert engine.fast_rate()==5
    gentle=[clock_gentle_factors(480,t,0,2,'together',max_hz=10)[0] for t in times]
    assert min(gentle)<.3 and max(gentle)==1


def test_fast_audio_hits_are_bounded_and_confirmations_leave_low_frames():
    effect=HitFlashes();accepted=[];values=[]
    hits=[dict(id=i+1,at=i*.1,kind='percussion',qualified=True,strength=1) for i in range(20)]
    for now in np.arange(0,2,.02):
        confirmed=[h for h in hits if h['at']+.06<=now]
        before=effect.flashes
        values.append(effect.factors(confirmed,float(now),2,'percussion','together',fast_max_hz=10)[0])
        if effect.flashes>before:accepted.append(effect.last_flash)
    assert len(accepted)>=10
    assert min(np.diff(accepted))>=.1-1e-9
    assert .2 in values and 1 in values
    # Sustained high output must not grow when delayed attacks bunch together.
    runs=[];run=0
    for value in values:
        if value==1:run+=1
        else:runs.append(run);run=0
    assert max(runs+[run])<=3


def test_short_cue_flash_burst_requires_entertainment_optin_and_ignores_whites():
    cue=Cue(track_id='test',type='DROP',position=0,effect='DROP_RELEASE',
            envelope=Envelope(attack=.05,flash_hz=10,flash_seconds=.6))
    regular=envelope(cue,.08)
    assert regular['level']>.65
    assert envelope(cue,.08,flash_limit=10)['level']==.2
    assert envelope(cue,.08,flash_limit=10,slow=True)['level']>.2
    assert envelope(cue,.08,flash_limit=10,reduced=True)['level']>.2
    assert envelope(cue,.68,flash_limit=10)['level']>.2
    engine=Engine(MockClient())
    engine.settings=Settings(stream_fps=50,fast_effects=True,fast_max_hz=10)
    engine.events.options=EventOptions(enabled=True,output='entertainment',reduced_motion=False)
    engine.events.trigger(cue,100)
    white=MockClient().lights[2]
    assert engine.event_target(None,25,white,100.08)[1]>.2*25
    assert engine.event_target('#c65e45',60,MockClient().lights[0],100.08)[1]>.2*60  # REST fallback
    engine.stream=object()
    assert engine.event_target('#c65e45',60,MockClient().lights[0],100.08)[1]==pytest.approx(.2*60)
    engine.events.options.output='rest'
    assert engine.event_target('#c65e45',60,MockClient().lights[0],100.08)[1]>.2*60
    engine.events.options.output='entertainment'
    engine.settings.fast_effects=False
    assert engine.event_target('#c65e45',60,MockClient().lights[0],100.08)[1]>.2*60


def test_fast_settings_and_preview_api_preserve_old_cues_without_starting_capture(monkeypatch,tmp_path):
    from app import main,config
    monkeypatch.setattr(config,'MOCK_MODE',True);monkeypatch.setattr(config,'MUSIC_ENABLED',False)
    monkeypatch.setattr(config,'DATA_DIR',tmp_path)
    with TestClient(main.app) as client:
        assert client.get('/api/state').json()['settings']['stream_fps']==20
        for settings in [{'stream_fps':60},{'fast_max_hz':11}]:
            assert client.put('/api/settings',json=settings).status_code==422
        assert client.put('/api/settings',json={'stream_fps':50,'fast_effects':True,'fast_max_hz':10}).status_code==200
        assert not main.audio.running
        options=client.get('/api/events').json()['options']
        client.put('/api/events/options',json={**options,'enabled':True,'output':'entertainment','reduced_motion':False})
        cue={'track_id':'test','type':'FINAL_IMPACT','position':5,'envelope':{'flash_hz':10,'flash_seconds':.6}}
        saved=client.put('/api/events/cue',json=cue).json()
        assert saved['envelope']['flash_hz']==10
        preview=client.post('/api/events/preview',json=saved).json()
        assert len(preview['samples'])>101
        assert any(s['level']==.2 and s['white_level']>.2 for s in preview['samples'])
        assert main.engine.stream is None and not main.audio.running
        assert Envelope.model_validate({'attack':.25}).flash_hz==0
        state=client.get('/api/events').json()
        assert state['stream_fps']==50 and state['fast_rate']==10
        page=client.get('/').text
        assert 'data-setting="stream_fps"' in page and 'cueFlashHz' in page


def test_dashboard_saves_fps_and_fast_optin_as_correct_types():
    node=shutil.which('node')
    if not node:pytest.skip('Node is needed for dashboard-handler verification')
    root=Path(__file__).resolve().parents[1]
    result=subprocess.run([node,'tests/settings_browser.cjs'],cwd=root,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr


def test_fifty_fps_event_burst_does_not_increase_white_rest_rate(monkeypatch):
    from app.animation import engine as module
    now=[100.];monkeypatch.setattr(module.time,'monotonic',lambda:now[0])
    async def scenario():
        engine=Engine(MockClient());engine.settings=Settings(stream_fps=50,fast_effects=True,fast_max_hz=10,bpm_source='manual')
        engine.events.options=EventOptions(enabled=True,output='entertainment',reduced_motion=False)
        await engine.start()
        engine.events.trigger(Cue(track_id='manual',type='FINAL_IMPACT',position=0,
            envelope=Envelope(attack=.05,flash_hz=10,flash_seconds=.6)),100)
        updates=[]
        for i in range(1,601):
            now[0]=100+i*.005
            await engine.apply()
            before=len(engine.client.commands)
            await engine.rest_music(engine.lights[2:])
            updates.extend((id,now[0],p) for id,p in engine.client.commands[before:])
        assert engine.stream.sequence==151
        for light in ('2','3'):
            times=[100.]+[at for id,at,p in updates if id==light]
            assert all(b-a>=2-1e-9 for a,b in zip(times,times[1:]))
        assert all('color' not in p and p['dynamics']['duration']>=1000 for id,at,p in updates)
        await engine.restore()
        assert not engine.stream and not engine.white_task
    asyncio.run(scenario())
