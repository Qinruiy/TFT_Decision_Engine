import pytest
from PIL import Image, ImageDraw
from tft_assistant.data import DataStore
from tft_assistant.visual_attributes import ItemIcons, scan_unit_slots, base_item_id
from tft_assistant.board_directions import BoardScanStabilizer

BLADE = 'DA_GuinsoosRageblade'


def test_shifted_blades_and_other_items(monkeypatch):
    monkeypatch.setenv('TDE_TW', '1')
    catalog = DataStore().load()
    from scripts.offline_assets import ensure_offline_assets
    ensure_offline_assets(catalog)
    assert catalog.resolve('鬼索之刃', 'items') == BLADE
    icons = ItemIcons(catalog)
    templates = dict(icons.templates)
    if BLADE not in templates:
        pytest.skip('Requires cached Riot equipment icons')
    def read(key, slot, dx):
        image = Image.new('RGB', (2560, 1440), '#76757b')
        ImageDraw.Draw(image).rectangle((900,690,1000,695), fill='#00dc11')
        image.paste(Image.fromarray(templates[key]), (885 + slot*33 + dx, 706))
        return scan_unit_slots(image, icons)[0]['items']
    for slot in range(3):
        for dx in (0,6,9):
            assert read(BLADE, slot, dx) == [BLADE]
    for key in ('DA_InfinityEdge', 'DA_LastWhisper', 'DA_RedBuff'):
        assert BLADE not in read(key, 1, 6)
    assert base_item_id(read(BLADE+'Radiant', 2, 6)[0]) == BLADE


def test_blade_confirmed_only_by_real_frames():
    tracker = BoardScanStabilizer(remember_rageblade=True)
    scan = {'equipped_items':[BLADE]}
    tracker.stabilize(scan, 1)
    tracker.stabilize({}, 6)
    assert not tracker.stabilize({}, 200).get('equipped_items')
    tracker.stabilize(scan, 210)
    tracker.stabilize(scan, 215)
    for field in ('inventory_items','bench_equipped_items'):
        moved = tracker.stabilize({field:[BLADE]}, 220)
        assert not moved.get('equipped_items')
        assert moved[field] == [BLADE]
    hidden = tracker.stabilize({}, 1250)
    assert hidden['equipped_items'] == [BLADE]
    assert hidden['rageblade_visible'] == 0 and hidden['rageblade_carried'] == 1
    tracker.reset()
    assert not tracker.stabilize({}, 1260).get('equipped_items')
