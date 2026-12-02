import asyncio
import math
import time
from contextlib import suppress
from app.hue.models import Settings
from app.hue.controller import command
from app.hue.entertainment import EntertainmentSession, STREAM_MODES
from app.palette.convert import hex_to_xy
from app.palette.gamut import map_gamut
from app.animation.modes import frame
from app.animation.beats import BeatLock, clock_gentle_factors, clock_flash_factors, HitFlashes, palette_color
from app.animation.music_brightness import grouped_beat_factor, grouped_beat_factors, energy_factor
from app.events.runtime import EventRuntime
from app.animation.cadence import FrameCadence

class Engine:
    def __init__(self, client):
        self.client=client; self.lights=[]; self.settings=Settings()
        self.palette=['#c65e45','#6d79be','#dfaa65','#456f79']
        self.status='stopped'; self.error=None; self.snapshot=None; self.saved_settings={}
        self.lock=asyncio.Lock(); self.lifecycle_lock=asyncio.Lock(); self.started=time.monotonic()
        self.stream=None; self.stream_factory=EntertainmentSession; self.audio=None
        self.hit_flashes=HitFlashes();self.beat_lock=BeatLock()
        self.wake=asyncio.Event()
        self.white_task=None; self.rest_brightness={}; self.rest_off={}; self.rest_error=None
        self.rest_lock=asyncio.Lock()
        self.silence_since=None;self.sound_since=None;self.audio_checked_at=-float('inf')
        self.waiting_restored=True;self.playback_message=None
        self.drop_cursor=0;self.palette_shift=0;self.drop_until=0
        self.events=EventRuntime();self.event_rest={};self.cadence=FrameCadence()

    def fast_rate(self):
        # Four transmitted frames per high/low cycle; never claim that packet
        # cadence measures the physical bulb's refresh rate.
        return min(self.settings.fast_max_hz,self.settings.stream_fps/4,10) if self.settings.fast_effects else 0

    def streaming_requested(self):
        return self.settings.mode in STREAM_MODES or (self.events.options.enabled and self.events.options.output=='entertainment' and self.settings.mode!='music_brightness')

    def event_target(self, color, brightness, light, now):
        if not self.events.options.enabled:return color,brightness
        target=self.events.sample(now,slow=not light.color or self.stream is None,bpm=self.beat_clock()[0],
            flash_limit=self.fast_rate() if self.events.options.output=='entertainment' else 0,flash_low=self.settings.flash_low/100)
        ceiling=self.settings.brightness if light.color else self.settings.white_fill
        if target is None:return color,(ceiling if self.events.options.reduced_motion else brightness)*.65
        if target['motion'] and light.color:
            color=palette_color(self.palette,target['motion'],1 if light.role=='COLOR_RIGHT' else 0)
        return color,ceiling*target['level']

    def uses_audio_hits(self):
        return self.settings.mode in STREAM_MODES and self.settings.flash_trigger!='bpm'

    def pulse_trigger(self):
        """The trigger in effect: the BPM clock (alone or locked to drums) follows drum hits until a tempo locks."""
        trigger=self.settings.flash_trigger
        if trigger in ('bpm','beat_drums') and self.settings.bpm_source=='audio' and self.follows_audio() and self.beat_clock()[0] is None:
            return 'percussion'
        return trigger

    def follows_audio(self):
        return bool(self.audio and self.audio.running and hasattr(self.audio,'music_energy'))

    def white_music_active(self):
        return self.events.options.enabled or self.settings.mode in STREAM_MODES or (
            self.settings.mode!='music_brightness' and self.settings.white_response=='music' and self.follows_audio())

    def reset_audio_wait(self):
        self.silence_since=None;self.sound_since=None;self.audio_checked_at=-float('inf')
        self.playback_message=None;self.waiting_restored=True

    async def check_audio(self):
        # RMS covers the last second. Add two seconds of silence so brief musical
        # gaps do not release the stream or repeatedly restore the bulbs.
        now=time.monotonic()
        if now-self.audio_checked_at<.25: return
        self.audio_checked_at=now
        async with self.lifecycle_lock:
            if self.status not in ('running','waiting_audio') or not self.follows_audio():
                self.silence_since=None;self.sound_since=None
                return
            energy=self.audio.music_energy()
            if self.status=='running':
                if energy is not None and energy>=.00005:
                    self.silence_since=None
                    return
                if self.silence_since is None:self.silence_since=now
                if now-self.silence_since<2:return
                self.status='waiting_audio';self.waiting_restored=False;self.sound_since=None
            if not self.waiting_restored:
                # Let an intentional final decay finish before restoring after silence.
                if self.events.options.enabled and self.events.paused_at is None:
                    target=self.events.sample(now,slow=True)
                    if self.events.active and target is not None and not target['done']:
                        self.status='running'
                        return
                await self._stop_stream()
                await self._restore_snapshot(clear=False)
                self.waiting_restored=True
                self.playback_message='Lights restored after silence. Waiting for music to resume.'
            if energy is None or energy<.00015:
                self.sound_since=None
                return
            if self.sound_since is None:self.sound_since=now
            if now-self.sound_since<.5:return
            if self.settings.mode in STREAM_MODES and any(light.enabled and light.color for light in self.lights) and self.pulse_trigger()=='bpm' and self.beat_clock()[0] is None:
                self.playback_message='Music resumed. Waiting for a reliable BPM before restarting the beat effect.'
                return
            await self._start(allow_empty=True)

    async def refresh(self):
        found=await self.client.discover_lights();old={light.id:light for light in self.lights}
        for light in found:
            if light.id in old:
                for key in ('name','role','enabled'): setattr(light,key,getattr(old[light.id],key))
            elif light.id in self.saved_settings:
                for key,value in self.saved_settings[light.id].model_dump().items(): setattr(light,key,value)
        self.lights=found;self.error=None

    def beat_clock(self):
        if self.settings.bpm_source=='audio':
            bpm=self.audio.current_bpm() if self.audio else None
            return bpm, self.audio.phase_at if bpm else None
        return self.settings.bpm,self.started

    def music_factor(self, now):
        bpm,phase_at=self.beat_clock();low=self.settings.flash_low/100
        if self.uses_audio_hits() and self.follows_audio():
            bpm=self.audio.current_bpm();phase_at=self.audio.phase_at
        if bpm and phase_at is not None: return grouped_beat_factor(bpm,phase_at,now,low)
        energy=self.audio.music_energy() if self.audio and hasattr(self.audio,'music_energy') else None
        return energy_factor(energy,low) if energy is not None else 1

    def collect_drops(self,now):
        if self.events.options.enabled and self.events.options.live_trigger:return
        if not self.audio or not hasattr(self.audio,'recent_drops'):return
        for drop in self.audio.recent_drops(self.drop_cursor):
            self.drop_cursor=drop['id']
            if self.settings.drop_response=='accent' and 0<=now-drop['at']<1:
                self.palette_shift+=1;self.drop_until=now+.6

    def capture_snapshot(self):
        if self.snapshot is None: self.snapshot=[]
        captured={light.id for light in self.snapshot}
        # Unselected bulbs are also controlled while running, so save them before
        # switching them off. Keep their original state across selection changes.
        self.snapshot.extend(light.model_copy(deep=True) for light in self.lights if light.id not in captured)

    async def off_unselected(self):
        async with self.rest_lock:
            if self.status not in ('starting','running'): return
            self.capture_snapshot()
            now=time.monotonic()
            for light in self.lights:
                if light.enabled:
                    self.rest_off.pop(light.id,None)
                    continue
                self.rest_brightness.pop(light.id,None)
                previous=self.rest_off.get(light.id)
                if previous is not None and now-previous<2: continue
                if previous is not None or light.on:
                    await self.client.update(light.id,{'on':{'on':False},'dynamics':{'duration':1000}})
                    light.on=False;light.preview_color=None
                self.rest_off[light.id]=time.monotonic()

    async def rest_music(self, lights, *, steady=False, force=False):
        async with self.rest_lock:
            now=time.monotonic()
            # White lamps use their own floor and pattern; colour bulbs (brightness-only
            # mode) keep the pulse floor.
            white_low=self.settings.white_floor/100
            factor=1 if steady else self.music_factor(now)
            # Rescale the pulse-floor envelope onto the white floor.
            colour_low=self.settings.flash_low/100
            white_factor=1 if steady else white_low+(1-white_low)*max(0,factor-colour_low)/max(1e-9,1-colour_low)
            whites=sorted((l for l in lights if not l.color and l.enabled),
                key=lambda l:({'WHITE_LEFT':0,'WHITE_RIGHT':1}.get(l.role,2),l.id))
            white_factors={}
            bpm,phase_at=self.beat_clock()
            if self.uses_audio_hits() and self.follows_audio():
                bpm=self.audio.current_bpm();phase_at=self.audio.phase_at
            if not steady and bpm and phase_at is not None and self.settings.white_pattern=='alternate':
                white_factors=dict(zip((l.id for l in whites),grouped_beat_factors(bpm,phase_at,now,len(whites),'staggered',white_low)))
            for light in lights:
                if not light.enabled or not light.dimming: continue
                if self.events.options.enabled and now-self.event_rest.get(light.id,-float('inf'))<2:continue
                peak=self.settings.brightness if light.color else self.settings.white_fill
                brightness=max(1,round(peak*white_factors.get(light.id,factor if light.color else white_factor),1))
                _,brightness=self.event_target(None,brightness,light,now)
                previous=self.rest_brightness.get(light.id)
                if previous and not force:
                    if now-previous[1]<2 or abs(brightness-previous[0])<1: continue
                await self.client.update(light.id,command(light,brightness,duration=1))
                light.on=True;light.brightness=brightness
                self.rest_brightness[light.id]=(brightness,time.monotonic())
                self.event_rest[light.id]=time.monotonic()

    async def white_music(self):
        failures=0
        while True:
            await asyncio.sleep(min(30,.25*2**failures))
            if self.status!='running': continue
            try:
                # Keep these slow REST updates separate from fast color frames,
                # including in Static and when the white response is steady.
                await self.off_unselected()
                if self.white_music_active():
                    await self.rest_music([light for light in self.lights if not light.color],steady=self.settings.white_response=='steady')
                self.rest_error=None;failures=0
            except Exception as exc:
                self.rest_error='Background light update failed: '+str(exc)
                failures=min(7,failures+1)

    async def apply(self, elapsed=0, *, only_if_running=False):
        async with self.lock:
            if only_if_running and self.status!='running': return
            now=time.monotonic();self.events.tick(now)
            if self.stream and not self.cadence.ready(now,self.settings.stream_fps):return
            if self.settings.mode=='music_brightness':
                await self.rest_music(self.lights)
                return
            if self.settings.mode in STREAM_MODES:
                if self.stream is None:
                    if any(light.enabled and light.color for light in self.lights):
                        raise ValueError('Click Start to initialize Hue Entertainment for beat effects')
                    if self.status=='starting':
                        await self.rest_music([light for light in self.lights if not light.color],steady=self.settings.white_response=='steady',force=True)
                    return
                bpm,phase_at=self.beat_clock()
                now=time.monotonic(); low=self.settings.flash_low/100
                fast_rate=self.fast_rate() or None
                self.collect_drops(now)
                offset_seconds=self.settings.timing_offset_ms/1000
                trigger=self.pulse_trigger();listening=bool(self.audio and self.audio.running)
                if trigger=='beat_drums':
                    # The tempo clock, pulled onto the actual kicks and snares.
                    bpm,phase_at=self.beat_lock.update(self.audio.recent_hits(self.beat_lock.cursor) if listening else [],now,bpm,phase_at)
                if phase_at is not None:phase_at+=offset_seconds
                colors=sorted((light for light in self.lights if light.enabled and light.color),
                              key=lambda light:({'COLOR_LEFT':0,'COLOR_RIGHT':1}.get(light.role,2),light.id))
                factors=[1]*len(colors)
                if trigger not in ('bpm','beat_drums'):
                    if self.audio and self.audio.running:
                        factors=self.hit_flashes.factors(self.audio.recent_hits(self.hit_flashes.cursor),now,len(colors),
                            trigger,self.settings.flash_pattern,self.settings.flash_sensitivity,self.settings.beat_every,low,
                            mode=self.settings.mode,offset=offset_seconds,period=60/(bpm or 120),accent=now<self.drop_until,roll_max_hz=self.settings.roll_max_hz,fast_max_hz=fast_rate)
                elif bpm and phase_at is not None:
                    if self.settings.mode=='beat_flash':
                        factors=clock_flash_factors(bpm,now,phase_at,len(colors),self.settings.flash_pattern,self.settings.beat_every,low,accent=now<self.drop_until,max_hz=fast_rate or 3)
                    else:
                        factors=clock_gentle_factors(bpm,now,phase_at,len(colors),self.settings.flash_pattern,self.settings.beat_every,low,max_hz=fast_rate or 4)
                    if trigger=='beat_drums' and listening:
                        # Snare rolls add their faster hits on top of the steady beat.
                        rolls=self.hit_flashes.factors(self.audio.recent_hits(self.hit_flashes.cursor),now,len(colors),
                            'rolls',self.settings.flash_pattern,self.settings.flash_sensitivity,1,low,
                            mode=self.settings.mode,offset=offset_seconds,period=60/bpm,accent=now<self.drop_until,roll_max_hz=self.settings.roll_max_hz,fast_max_hz=fast_rate)
                        factors=[max(a,b) for a,b in zip(factors,rolls)]
                if self.settings.mode=='beat_gentle' and now<self.drop_until:
                    factors=[low+(1-low)*math.sqrt(max(0,(factor-low)/(1-low))) for factor in factors]
                values={}
                if self.status=='starting':
                    await self.rest_music([light for light in self.lights if not light.color],steady=self.settings.white_response=='steady',force=True)
                for light,factor in zip(colors,factors):
                    offset=1 if light.role=='COLOR_RIGHT' else 0
                    color=self.palette[offset%len(self.palette)]
                    if self.settings.pulse_palette=='cycle':
                        position=(now-self.started)/(self.settings.palette_every*60/bpm) if bpm else (now-self.started)/self.settings.speed
                        color=palette_color(self.palette,position+self.palette_shift,offset)
                    brightness=self.settings.brightness*factor
                    color,brightness=self.event_target(color,brightness,light,now)
                    xy=map_gamut(hex_to_xy(color),light.gamut)
                    values[light.id]=(*xy,brightness/100)
                    light.on=True;light.xy=xy;light.brightness=brightness;light.preview_color=color
                await self.stream.send(values)
                self.cadence.sent(now,time.monotonic(),self.settings.stream_fps)
                return
            if self.status=='starting' and self.white_music_active():
                await self.rest_music([light for light in self.lights if not light.color],force=True)
            values={}
            for light in self.lights:
                if not light.enabled or (not light.color and self.white_music_active()): continue
                offset=1 if light.role in ('COLOR_RIGHT','WHITE_RIGHT') else 0
                color,factor=frame(self.settings,self.palette,elapsed,offset)
                if self.settings.mode=='bpm' and self.settings.bpm_source=='audio':
                    bpm,phase_at=self.beat_clock()
                    if bpm and phase_at is not None:
                        factor=.75+.25*math.sin(2*math.pi*(time.monotonic()-phase_at)/max(4,960/bpm))
                    else: factor=1
                brightness=(self.settings.brightness if light.color else self.settings.white_fill)*factor
                color,brightness=self.event_target(color,brightness,light,now)
                if self.stream and light.color:
                    xy=map_gamut(hex_to_xy(color),light.gamut)
                    values[light.id]=(*xy,brightness/100)
                    light.on=True;light.xy=xy;light.brightness=brightness;light.preview_color=color
                    continue
                if self.events.options.enabled and now-self.event_rest.get(light.id,-float('inf'))<2:continue
                payload=command(light,brightness,color,self.settings.transition)
                await self.client.update(light.id,payload)
                self.event_rest[light.id]=time.monotonic()
                light.on=True;light.brightness=brightness;light.preview_color=color if light.color else None
                if 'color' in payload: light.xy=list(payload['color']['xy'].values())
            if values:
                await self.stream.send(values)
                self.cadence.sent(now,time.monotonic(),self.settings.stream_fps)

    async def _stop_stream(self):
        if self.white_task:
            self.white_task.cancel()
            with suppress(asyncio.CancelledError): await self.white_task
            self.white_task=None
        async with self.lock:
            if self.stream:
                stream=self.stream;self.stream=None
                await stream.stop()
            self.rest_brightness.clear();self.rest_off.clear();self.rest_error=None

    async def start(self):
        async with self.lifecycle_lock:
            await self._start()

    async def _start(self, *, allow_empty=False):
        was_waiting=self.status=='waiting_audio'
        restored=self.waiting_restored
        self.reset_audio_wait()
        self.status='starting'
        had_snapshot=self.snapshot is not None
        try:
            await self._stop_stream()
            if was_waiting and not restored:
                await self._restore_snapshot(clear=False)
            await self.refresh()
            enabled=any(light.enabled for light in self.lights)
            colors=any(light.enabled and light.color for light in self.lights)
            if not enabled and not allow_empty:
                raise ValueError('No bulbs are enabled. Select Enable bulb or Enable all four in Your lights, then click Start.')
            if enabled and self.settings.mode=='music_brightness' and not any(light.enabled and light.dimming for light in self.lights):
                raise ValueError('Enable at least one dimmable bulb for music brightness.')
            if colors and self.uses_audio_hits() and not (self.audio and self.audio.running):
                raise ValueError('Choose your audio input and press Listen before using audio-triggered pulses or flashes. A BPM estimate is not required.')
            silent=self.follows_audio() and (self.audio.music_energy() or 0)<.00005
            if colors and not silent and self.settings.mode in STREAM_MODES and self.pulse_trigger()=='bpm' and self.beat_clock()[0] is None:
                raise ValueError('Listening is not running, so there is no tempo yet. Choose a manual tempo or check Audio setup.')
            if silent:
                if had_snapshot and not was_waiting:await self._restore_snapshot(clear=False)
                self.status='waiting_audio'
                self.playback_message='Waiting for music. Lights remain in their original state.'
                return
            # A lamp can be changed while music is stopped. Save the bridge's
            # current state immediately before playback takes control again;
            # silent Start must not freeze a state that may later change.
            if was_waiting:self.snapshot=None
            self.capture_snapshot()
            self.started=time.monotonic()
            if self.streaming_requested() and (colors or (not allow_empty and self.settings.mode in STREAM_MODES)):
                stream=self.stream_factory(self.client)
                await stream.start(self.lights)
                self.stream=stream
                self.cadence.reset()
            self.hit_flashes.reset(getattr(self.audio,'hit_counter',0));self.beat_lock.reset(getattr(self.audio,'hit_counter',0))
            self.drop_cursor=getattr(self.audio,'drop_counter',0);self.palette_shift=0;self.drop_until=0
            if self.events.options.enabled:
                now=time.monotonic()
                t=self.events.clock.transport.model_copy(update={'position':self.events.clock.position(now),'playing':True,'seek':False})
                self.events.transport(t,now)
            await self.off_unselected()
            await self.apply()
        except Exception as exc:
            self.status='stopped';self.error=str(exc)
            try: await self._stop_stream()
            except Exception: pass
            raise
        self.status='running';self.error=None
        self.white_task=asyncio.create_task(self.white_music())
        self.wake.set()

    async def reconfigure_lights(self):
        async with self.lifecycle_lock:
            if self.status!='running': return
            if self.streaming_requested():
                # Removing the last color bulb releases Entertainment while the
                # slow worker continues to keep unselected bulbs off.
                await self._start(allow_empty=True)
            else:
                await self.off_unselected()
                await self.apply(only_if_running=True)


    async def pause(self):
        async with self.lifecycle_lock:
            self.events.follow_paused=False
            self.pause_events()
            self.status='paused';self.reset_audio_wait();await self._stop_stream()

    def pause_events(self):
        now=time.monotonic()
        t=self.events.clock.transport.model_copy(update={'position':self.events.clock.position(now),'playing':False,'seek':False})
        self.events.transport(t,now)

    async def stop(self):
        async with self.lifecycle_lock:
            self.events.follow_paused=False
            self.pause_events();self.events.clear()
            self.status='stopped';self.reset_audio_wait();await self._stop_stream()

    async def _restore_snapshot(self, *, clear=True):
        async with self.lock:
            for light in self.snapshot or []:
                payload=command(light,light.brightness,duration=self.settings.transition,on=light.on)
                if light.color and light.xy: payload['color']={'xy':dict(zip(('x','y'),light.xy))}
                await self.client.update(light.id,payload)
            if clear:self.snapshot=None
        await self.refresh()

    async def restore(self):
        async with self.lifecycle_lock:
            self.events.follow_paused=False
            self.pause_events();self.events.clear()
            self.status='stopped';self.reset_audio_wait();await self._stop_stream()
            await self._restore_snapshot()

    async def run(self):
        failures=0
        while True:
            interval=self.cadence.delay(time.monotonic(),self.settings.stream_fps) if self.status=='running' and self.stream else .05 if self.status=='running' and self.events.options.enabled else .25 if self.follows_audio() or (self.status=='running' and self.settings.mode=='music_brightness') else 2
            try:
                await asyncio.wait_for(self.wake.wait(),timeout=min(30,interval*2**failures))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                await self.check_audio()
                if self.status!='running' or (self.settings.mode=='static' and not self.events.options.enabled):
                    failures=0
                    continue
                await self.apply(time.monotonic()-self.started,only_if_running=True)
                self.error=None;failures=0
            except Exception as exc:
                self.error=str(exc);failures=min(4,failures+1)
                if self.stream:
                    self.status='stopped'
                    try: await self._stop_stream()
                    except Exception: pass
