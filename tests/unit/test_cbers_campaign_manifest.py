import copy
import socket

import pytest

from app.cache.campaign_manifest import bdc_config, campaign_config, fingerprint, manifest_for_point
from tests.unit.test_campaign_manifest import bdc_campaign


def cbers_campaign(**changes):
    campaign = bdc_campaign(collection='CB2B-HRC-L2-DN-1', selectionStrategy='catalog_cloud',
                            profiles=['catalog-rgb'], defaultProfile='catalog-rgb')
    campaign['imageType'] = 'cbers'
    campaign['bdcConfig'].update(changes)
    return campaign


def test_cbers_manifest_accepts_dynamic_catalog_profiles_without_network(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: pytest.fail('Consulta de rede no manifesto'))
    campaign = cbers_campaign(profiles=['catalog-future', 'catalog-rgb', 'catalog-rgb'])
    original = copy.deepcopy(campaign)
    assert bdc_config(campaign)['profiles'] == ['catalog-future', 'catalog-rgb']
    config = campaign_config(campaign)
    assert config['source'] == 'bdc'
    assert config['layer'] == 'cbers'
    assert config['visualizations'] == ['catalog-rgb']
    items = list(manifest_for_point({'_id': 'p1', 'lat': -16, 'lon': -49}, config))
    assert items and all(i['params']['source'] == 'bdc' for i in items)
    assert all(i['params']['visparam'] == 'catalog-rgb' for i in items)
    assert all('layer' not in i['params'] for i in items)
    assert campaign == original


@pytest.mark.parametrize('profile', ['catalog-', 'rgb', 'catalog-../bad', 'catalog-x/y',
                                     'catalog-x?token=a', 'catalog-x\n', 'catalog-' + 'a' * 93,
                                     'catalog-á', None, {}, 1])
def test_cbers_manifest_rejects_unsafe_profiles(profile):
    with pytest.raises(ValueError):
        bdc_config(cbers_campaign(profiles=[profile], defaultProfile=profile))


@pytest.mark.parametrize('collection,strategy', [
    ('CB2B-HRC-L2-DN-1', 'local_cloud'), ('CB4-WFI-L4-SR-1', 'local_unusable'),
    ('CBERS-WFI-8D-1', 'local_cloud'), ('CBERS4-WFI-16D-2', 'local_cloud'),
    ('CBERS4-MUX-2M-1', 'local_cloud'), ('AMZ1-WFI-L4-SR-1', 'catalog_cloud'),
    ('../CB4-WFI-L4-SR-1', 'catalog_cloud'), ('landsat-2', 'catalog_cloud'),
])
def test_cbers_manifest_rejects_incompatible_strategy(collection, strategy):
    with pytest.raises(ValueError):
        bdc_config(cbers_campaign(collection=collection, selectionStrategy=strategy))


@pytest.mark.parametrize('strategy', ['local_cloud', 'catalog_cloud'])
def test_sr_manifest_accepts_local_or_catalog_selection(strategy):
    assert bdc_config(cbers_campaign(collection='CB4-WFI-L4-SR-1', selectionStrategy=strategy))['selectionStrategy'] == strategy


def test_cbers_cannot_fall_back_to_gee():
    campaign = cbers_campaign()
    campaign['imagerySource'] = 'gee'
    with pytest.raises(ValueError):
        campaign_config(campaign)


@pytest.mark.parametrize('sensor,collection,profile,config_hash,tile_hash', [
    ('landsat', 'landsat-2', 'landsat-tvi-true',
     'de047a1e346ed7e1efbbb450539c22d7483d3484714471df587fe6d0899d53c1',
     'bdc:532e8c79c880bc8467aa505feb1142614a3fa2d139c9dda36e7f54297848bcaf'),
    ('sentinel-2', 'S2_L2A-1', 'tvi-rgb',
     'f4a4cb43b235ee1fbf31070b8d05b12dddd451602522f250dc45eab5334afb88',
     'bdc:79f54d58a070c7cda88ecffdb844915543e1028fa5ae41e16c004723436da5d0'),
])
def test_legacy_manifest_hashes_remain_identical(monkeypatch, sensor, collection, profile, config_hash, tile_hash):
    import importlib
    offline_tiles = importlib.import_module('app.modules.bdc.offline_tiles')
    monkeypatch.setattr(offline_tiles, 'renderer_revision', lambda: 'legacy-renderer')
    campaign = bdc_campaign(collection=collection, profiles=[profile], defaultProfile=profile)
    campaign['imageType'] = sensor
    config = campaign_config(campaign)
    assert fingerprint(config) == config_hash
    assert next(manifest_for_point({'_id': 'p1', 'lat': -16, 'lon': -49}, config))['key'] == tile_hash
