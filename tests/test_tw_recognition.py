from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont
from pathlib import Path
from tft_assistant.data import DataStore
from tft_assistant.board_scanner import FastBoardScanner, _shop_reading
from tft_assistant.augment_pillar import _crop_glyph_square


@pytest.fixture
def scanner(monkeypatch):
    monkeypatch.setenv('TDE_TW', '1')
    catalog = DataStore().load()
    from scripts.offline_assets import ensure_offline_assets
    ensure_offline_assets(catalog)
    return FastBoardScanner(catalog)


def test_plus_icon_download_and_cache(tmp_path, monkeypatch):
    import io
    from tft_assistant import augment_pillar as pillar
    uid = 'DA_AllThatShimmers+'
    cat = SimpleNamespace(season=19, version='16.24.1', entities={
        'augments': {uid: {'image': {'full': uid + '.png'}}}})
    folder = pillar.augment_icon_directory(cat, tmp_path)
    folder.mkdir()
    for i in range(51):
        (folder / f'{i}.png').touch()
    assert pillar.missing_augment_icons(cat, folder)
    data = io.BytesIO()
    Image.new('RGB', (64, 64)).save(data, 'PNG')
    with patch.object(pillar.urllib.request, 'urlopen', return_value=io.BytesIO(data.getvalue())) as fetch:
        assert pillar.fetch_augment_icons(cat, tmp_path) == 1
        assert fetch.call_args.args[0].full_url.endswith('/DA_AllThatShimmers%2B.png')
        assert not pillar.missing_augment_icons(cat, folder)
        assert pillar.fetch_augment_icons(cat, tmp_path) == 1
        fetch.assert_called_once()


def test_unique_offered_variant():
    from tft_assistant.augment_pillar import offered_matches
    base = 'DA_AllThatShimmers'
    plus = base + '+'
    assert offered_matches([base], [plus, 'B', 'C']) == {plus}
    assert offered_matches([plus], [base, 'B']) == {base}
    assert not offered_matches([base], [base, plus])
    assert not offered_matches([base], [plus], [base])
    assert not offered_matches([base], [plus], [plus])
    assert not offered_matches(['DA_BoosterPack'], ['DA_BoosterPackPlus'])


def test_pillar_strip_matches_full_frame(scanner):
    from tft_assistant.augment_pillar import PILLAR_BOX
    frame = Image.new('RGB', (3840, 2160), 'grey')
    draw = ImageDraw.Draw(frame)
    draw.rectangle((958, 508, 1101, 579), fill='black')
    for x in (972, 1044):
        draw.ellipse((x, 522, x + 42, 564), fill='gold')
    box = tuple(round(f * s) for f, s in zip(PILLAR_BOX, frame.size * 2))
    full = scanner.pillar.read(frame)
    assert full['count'] == 2
    strip = scanner.pillar.read(frame.crop(box), client_size=frame.size)
    assert strip['slots'] == full['slots']
    assert not scanner.pillar.read(frame.crop(box), client_size=(2560, 1440))['slots']


def test_yone_both_scans(scanner):
    image = Image.new('RGB', (2560,1440), 'white')
    batch = SimpleNamespace(txts=['狂凝', '牙凝', '狡凝', '凝', '阿璃'], scores=[.62,.55,.71,.99,.71])
    crops = {f'shop_{i+1}': None for i in range(5)}
    expected = ['DA_Yone19'] * 3 + [None, None]
    with patch.object(scanner, '_recognize', return_value=batch), patch('tft_assistant.board_scanner._text_crops',return_value=crops):
        assert scanner.scan_shop_only(image)['shop_units'] == expected
        assert scanner._read_text(image)['shop_units'] == expected
    assert _shop_reading('狂凝', .54, scanner.catalog) is None
    assert _shop_reading('阿璃', .72, scanner.catalog) == 'DA_19_Ahri'


@pytest.mark.parametrize('font_name', ['msjhbd', 'msyhbd'])
def test_yone_fonts(scanner, font_name):
    path = Path('C:/Windows/Fonts') / (font_name + '.ttc')
    if not path.exists():
        pytest.skip('Windows Chinese font required')
    image = Image.new('RGB', (2560,1440), '#132335')
    draw = ImageDraw.Draw(image)
    for i in range(5):
        draw.text((646+268*i,1409), '犽凝', font=ImageFont.truetype(str(path),20+i*2),fill='white',anchor='lm')
    assert scanner.scan_shop_only(image)['shop_units'] == ['DA_Yone19']*5
    assert scanner._read_text(image)['shop_units'] == ['DA_Yone19']*5


@pytest.mark.parametrize('stage,choices,expected', [
    ('3-2', ['DA_SpreadingRootsPlus','DA_CyberneticImplants_Gold','DA_HealingOrbsII'], 'DA_SpreadingRootsPlus'),
    ('4-2', ['DA_GildedSteel','DA_GlassCannon_Gold','DA_ArcaneViktory'], 'DA_ArcaneViktory'),
])
def test_offer_icon_scales(scanner, stage, choices, expected):
    pillar = scanner.pillar
    path = pillar._loaded_dir / (hashlib.sha256(expected.encode()).hexdigest()[:20]+'.png')
    if not path.is_file():
        pytest.skip('Requires cached game icons')
    with Image.open(path) as icon:
        rgb = np.asarray(icon.convert('RGB'))
    for scale in (0,.04,.08,.12,.16,.19):
        crop = cv2.resize(_crop_glyph_square(rgb,scale),(38,38),interpolation=cv2.INTER_AREA)
        result = pillar.match_patch(crop, prefer_ids=set(choices), stage=stage,slot_idx=int(stage[0])-2)
        assert result['id'] == expected
    assert pillar.match_patch(np.zeros((38,38,3),dtype=np.uint8), prefer_ids=set(choices))['id'] is None
