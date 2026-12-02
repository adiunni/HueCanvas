import asyncio
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.audio import live, routing


def console_input(monkeypatch, samples):
    opened = []

    class Stream:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.closed = False
            opened.append(self)

        def start(self):
            self.options['callback'](samples.tobytes(), len(samples), None, None)

        def close(self):
            self.closed = True

    monkeypatch.setattr(live, 'sd', type('SD', (), {'RawInputStream': Stream}))
    monkeypatch.setattr(live, 'input_devices', lambda: [
        {'id': 7, 'name': 'USB master return', 'channels': 4, 'sample_rate': 12000, 'hostapi': 0},
    ])
    return opened


def test_master_pair_excludes_louder_cue_and_preserves_stereo_polarity(monkeypatch):
    t = np.arange(12000) / 12000
    cue = .7 * np.sin(2 * np.pi * 3000 * t)
    master = .1 * np.sin(2 * np.pi * 100 * t)
    opened = console_input(monkeypatch, np.column_stack((cue, cue, master, -master)).astype('float32'))

    async def scenario():
        audio = live.LiveBPM()
        try:
            await audio.start(7, channels=[3, 4])
            assert opened[0].options['channels'] == 4
            assert audio.status()['selected_channels'] == [3, 4]
            assert len(audio.status()['channel_levels']) == 2
            assert audio.music_energy() == pytest.approx(.1 / np.sqrt(2), rel=.001)
            assert audio.spectrum()['peak_frequency'] == pytest.approx(100, abs=2)
            assert audio.status()['device_hostapi'] == 0
        finally:
            await audio.stop()
        assert opened[0].closed and not audio.buffer

    asyncio.run(scenario())


def test_single_line_channel_and_invalid_selection_preserve_current_stream(monkeypatch):
    opened = console_input(monkeypatch, np.column_stack((np.ones(12000), np.ones(12000) * .02)).astype('float32'))

    async def scenario():
        audio = live.LiveBPM()
        try:
            await audio.start(7, channels=[2])
            assert opened[0].options['channels'] == 2
            assert audio.music_energy() == pytest.approx(.02)
            for channels in ([], [0], [5], [1, 1], [1, 2, 3], [True], [1.5]):
                with pytest.raises(ValueError, match='input channels'):
                    await audio.start(7, channels=channels)
                assert audio.running and not opened[0].closed and len(opened) == 1
        finally:
            await audio.stop()

    asyncio.run(scenario())


def test_direct_input_silence_does_not_require_blackhole(monkeypatch):
    console_input(monkeypatch, np.zeros((12000, 2), dtype='float32'))

    async def scenario():
        audio = live.LiveBPM()
        try:
            await audio.start(7)
            from tests.test_audio_reliability import until
            await until(lambda: audio.error is not None)
            assert 'master/record' in audio.error and 'BlackHole' not in audio.error
        finally:
            await audio.stop()

    asyncio.run(scenario())


def test_dj_copy_needs_no_speaker_aggregate_and_never_claims_app_is_routed(monkeypatch):
    from tests.test_audio_reliability import device
    devices = [device(1, 'BlackHole 2ch', 'bh'), device(2, 'DDJ-FLX4', 'flx')]
    changed = []

    class Core:
        def devices(self): return devices
        def default_output(self): return changed[-1] if changed else 2
        def set_output(self, id): changed.append(id)

    monkeypatch.setattr(routing.sys, 'platform', 'darwin')
    monkeypatch.setattr(routing, 'CoreAudio', Core)
    route = routing.routing_status(mode='dj')
    assert route['candidates'] == [{'id': 1, 'name': 'BlackHole 2ch'}]
    assert route['routed'] is None and not route['output_ready'] and not changed
    assert 'PC MASTER OUT' in route['message']
    with pytest.raises(ValueError): routing.set_music_output(2, mode='dj')
    route = routing.set_music_output(1, mode='dj')
    assert changed == [1] and route['output_ready'] and route['routed'] is None
    assert routing.describe_route(devices, 2)['candidates'] == []


def test_direct_input_routing_does_not_inspect_or_change_mac_output(monkeypatch):
    def forbidden(): raise AssertionError('Direct input must not use CoreAudio routing')
    monkeypatch.setattr(routing, 'CoreAudio', forbidden)
    route = routing.routing_status('DDJ-FLX4', 'input')
    assert route['routed'] is None and not route['available'] and not route['candidates']
    assert 'microphone' in route['message']


def test_input_inventory_excludes_output_only_devices(monkeypatch):
    class SD:
        @staticmethod
        def query_devices():
            return [
                dict(name='DDJ output', max_input_channels=0, max_output_channels=4, default_samplerate=48000, hostapi=0),
                dict(name='USB line input', max_input_channels=4, max_output_channels=0, default_samplerate=48000, hostapi=0),
            ]
    monkeypatch.setattr(live, 'sd', SD)
    devices = live.input_devices()
    assert len(devices) == 1 and devices[0]['id'] == 1 and devices[0]['channels'] == 4


def test_previous_device_is_resolved_by_identity_not_recycled_index(monkeypatch):
    from app import main
    audio = live.LiveBPM()
    audio.device_id = 1
    audio.device_name = 'USB master return'
    audio.device_hostapi = 0
    monkeypatch.setattr(main, 'audio', audio)
    devices = [dict(id=1, name='Microphone', hostapi=0), dict(id=7, name='USB master return', hostapi=0)]
    monkeypatch.setattr(main, 'input_devices', lambda: devices)
    assert asyncio.run(main.choose_input()) == 7
    devices.pop()
    with pytest.raises(ValueError, match='unavailable'):
        asyncio.run(main.choose_input())


def test_api_passes_master_channels_and_routing_mode_without_starting_on_reads(monkeypatch, tmp_path):
    from app import config, main
    opened = console_input(monkeypatch, np.zeros((12000, 4), dtype='float32'))
    monkeypatch.setattr(main, 'audio', live.LiveBPM())
    monkeypatch.setattr(main, 'input_devices', live.input_devices)
    monkeypatch.setattr(config, 'MOCK_MODE', True)
    monkeypatch.setattr(config, 'MUSIC_ENABLED', False)
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    routes = []
    monkeypatch.setattr(main, 'set_music_output', lambda *args: routes.append(args) or {'routed': None})
    with TestClient(main.app) as client:
        assert client.get('/api/audio/devices').status_code == 200
        assert client.get('/api/audio/routing?mode=input&input_name=USB').json()['routed'] is None
        assert not opened
        result = client.post('/api/audio/start', json={'device_id': 7, 'channels': [3, 4]})
        assert result.status_code == 200 and result.json()['selected_channels'] == [3, 4]
        assert opened[0].options['channels'] == 4
        result = client.post('/api/audio/routing', json={'device_id': 10, 'input_name': 'BlackHole 2ch', 'mode': 'dj'})
        assert result.status_code == 200 and routes == [(10, 'BlackHole 2ch', 'dj')]
        assert client.post('/api/audio/routing', json={'device_id': 10, 'mode': 'input'}).status_code == 422
    assert opened[0].closed


def test_audio_setup_browser():
    node = shutil.which('node')
    if not node: pytest.skip('Node is unavailable')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, 'tests/audio_setup_browser.cjs'], cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
