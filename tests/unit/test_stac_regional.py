import time
from contextlib import nullcontext
from unittest.mock import Mock

import fakeredis
import pytest

from app.cache.campaign_manifest import fingerprint
from app.modules.stac import access, regional, service
from app.modules.stac.errors import Deferred, Unavailable
from tests.unit.test_stac_api import client, store
from tests.unit.test_stac_render import scene
from tests.unit.test_stac_service import cache


def test_inspection_authorization(client, store, monkeypatch):
    token = 'x' * 40
    monkeypatch.setenv('STAC_SERVICE_TOKEN', token)
    store.db.campaign.update_one({}, {'$set': {'imagerySource': 'stac'}})
    publish = Mock(return_value=True)
    monkeypatch.setattr(regional, 'enqueue', publish)
    path = '/stac/inspection'
    data = dict(campaign_id='test', point_ids=['p'])
    headers = {'Authorization': 'Bearer ' + token}
    assert client.post(path, json=data).status_code == 401
    assert client.post(path, json=dict(data, point_ids=['p'] * 3), headers=headers).status_code == 422
    assert client.post(path, json=dict(data, provider='aws'), headers=headers).status_code == 422
    assert client.post(path, json=data, headers=headers).status_code == 202
    access.settings['STAC_AWS_FALLBACK'] = True
    assert client.post(path, json=data, headers=headers).status_code == 409
    publish.assert_called_once()


@pytest.mark.usefixtures('visual_catalog')
def test_order_and_pause(client, store, monkeypatch):
    store.db.campaign.update_one({}, {'$set': {'imagerySource': 'stac', 'initialYear': 2018}})
    store.db.points.insert_one(dict(_id='q', campaign='test', lat=-17, lon=-48))
    config = regional.eligible(store.db.campaign.find_one({}))
    p, q = list(store.db.points.find())
    first = list(regional.targets(config, [p, q]))
    assert len(first) == 36
    assert [v['period'] for v in first[:4]] == ['DRY', 'WET'] * 2
    assert all(v['year'] == 2020 for v in first)
    assert first[2] == next(regional.targets(config, [q]))
    assert len(list(regional.targets(config, [p, p]))) == 18
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(service, 'check_coordinator', lambda _: None)
    warm = Mock(side_effect=[Deferred(90), True, True])
    monkeypatch.setattr(service, 'prepare_spectra', warm)
    args = (store.db, redis, 'test', ['q', 'p'], fingerprint(config), time.time()+60)
    store.db.points.update_one({'_id': 'q'}, {'$set': {'campaign': 'other'}})
    with pytest.raises(Deferred) as exc:
        regional.advance(*args)
    assert exc.value.retry_after == 90
    assert regional.advance(*args) == 'more'
    assert regional.advance(*args) == 'more'
    assert [c.args[1]['period'] for c in warm.call_args_list] == ['DRY', 'DRY', 'WET']
    assert warm.call_args.args[1]['x'] == first[0]['x']
    store.db.campaign.update_one({}, {'$set': {'stacVisualization': 'calibrated'}})
    assert regional.advance(*args) == 'stale'


@pytest.mark.usefixtures('visual_catalog')
@pytest.mark.parametrize('layer,profile', [('landsat', 'landsat-tvi-false'), ('s2_harmonized', 'tvi-green')])
def test_projection_reused_without_png(cache, monkeypatch, tmp_path, layer, profile):
    import app.modules.stac.storage as storage

    params = dict(x=100, y=100, z=8, layer=layer, visparam=profile, period='DRY',
                  year=2020, month=1, composite_mode='BEST_IMAGE', stac_mode='original')
    monkeypatch.setattr(service, 'settings', {'STAC_SENTINEL_SOURCE': 'microsoft'})
    recipe = service.recipe_for(params)
    item = scene(tmp_path / 'bands', **dict.fromkeys(recipe['bands'], 13500 if layer == 'landsat' else 3000))
    if layer == 'landsat':
        item['assets']['qa_pixel'] = scene(tmp_path / 'quality', qa_pixel=64)['assets']['qa_pixel']
        item['assets']['mtl.json'] = 'metadata'
        monkeypatch.setattr('app.modules.stac.catalog._verify_mtl', lambda *args: None)
    item.update(revision='product', assets={k: str(v) for k, v in item['assets'].items()})
    search = Mock(return_value=[item])
    monkeypatch.setattr(service, 'search', search)
    monkeypatch.setattr(storage, 'surface_assets', lambda transport, selected, bands: selected)
    reads = []
    def source(self, selected, band):
        reads.append(band)
        return nullcontext(selected['assets'][band])
    monkeypatch.setattr(storage.Bands, 'open', source)
    with pytest.raises(Unavailable):
        service.prepare_spectra(cache.redis, dict(recipe, source='aws'))
    assert service.prepare_spectra(cache.redis, recipe)
    assert not cache.redis.keys('stac:png:*')
    assert service.generate(cache, recipe, False).data.startswith(b'\x89PNG')
    assert service.generate(cache, recipe, False).hit
    assert reads == (['qa_pixel'] if layer == 'landsat' else []) + recipe['bands']
    search.assert_called_once()


def test_cached_metadata_does_not_require_sas(cache):
    from app.modules.stac.catalog import AZURE, verified
    from app.modules.stac.storage import CatalogCache

    url = AZURE + 'product_MTL.json'
    transport = Mock()
    transport.json.return_value = {
        'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': 'product'}}
    }
    catalog = CatalogCache(transport, cache.redis)
    catalog.json(url)
    scene_data = {'revision': 'product', 'assets': {'mtl.json': url}}
    assert verified(catalog, [scene_data], {})[0]['revision'] == 'product'
    transport.json.assert_called_once_with(url)


def test_metadados_so_em_xml_na_origem(cache):
    from app.modules.stac.admission import Spacing
    from app.modules.stac.catalog import AZURE
    from app.modules.stac.errors import Missing
    from app.modules.stac.storage import CatalogCache

    found = {'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': 'product'}}}
    transport = Mock()
    catalog = CatalogCache(transport, cache.redis)
    # A cota da origem costuma adiar o segundo pedido: a tentativa seguinte parte do XML.
    transport.json.side_effect = [Missing(), Spacing(2), found]
    with pytest.raises(Spacing):
        catalog.json(AZURE + 'product_MTL.json')
    assert catalog.json(AZURE + 'product_MTL.json') == found
    assert catalog.json(AZURE + 'product_MTL.json') == found
    assert [call.args[0].rsplit('_', 1)[1] for call in transport.json.call_args_list] == [
        'MTL.json', 'MTL.xml', 'MTL.xml',
    ]
    transport.json.side_effect = Missing()
    with pytest.raises(Missing):
        catalog.json(AZURE + 'outro_MTL.json')


def test_cena_inexistente_na_origem_nao_prende_o_preparo(cache, monkeypatch):
    from app.modules.stac import catalog as source
    from app.modules.stac.admission import Spacing
    from app.modules.stac.catalog import ADAPTIVE, AZURE, verified
    from app.modules.stac.errors import Missing
    from app.modules.stac.storage import CatalogCache

    monkeypatch.setattr(source, '_signed', lambda transport, url: url)
    scenes = [{'revision': name, 'assets': {'mtl.json': f'{AZURE}{name}_MTL.json'}}
              for name in ('inexistente', 'disponivel')]
    requested = []

    class OneRequestPerRun:
        def __init__(self):
            self.used = False

        def json(self, url):
            if self.used:
                raise Spacing(2)
            self.used = True
            requested.append(url.removeprefix(AZURE))
            if 'inexistente' in url:
                raise Missing()
            return {'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': 'disponivel'}}}

    # O preparo é interrompido a cada pedido pelo intervalo mínimo entre chamadas à origem.
    for _ in range(6):
        catalog = CatalogCache(OneRequestPerRun(), cache.redis)
        try:
            found = next(verified(catalog, scenes, {'version': ADAPTIVE}))
            break
        except Spacing:
            continue
    else:
        pytest.fail(f'O preparo não avançou: {requested}')
    assert found['revision'] == 'disponivel'
    assert requested == ['inexistente_MTL.json', 'inexistente_MTL.xml', 'disponivel_MTL.json']


def test_regional_deduplication_and_publication_failure(client, store, monkeypatch):
    from app.tasks.cache_operations import prepare_stac_region

    server = fakeredis.FakeServer()
    monkeypatch.setattr(regional, 'coordinator', lambda: fakeredis.FakeRedis(server=server))
    monkeypatch.setattr(service, 'check_coordinator', lambda _: None)
    store.db.campaign.update_one({}, {'$set': {'imagerySource': 'stac'}})
    config = regional.eligible(store.db.campaign.find_one({}))
    hint = regional.InspectionHint(campaign_id='test', point_ids=['p', 'p'])
    send = Mock(side_effect=[OSError(), None])
    monkeypatch.setattr(prepare_stac_region, 'apply_async', send)
    with pytest.raises(OSError):
        regional.enqueue(hint, config)
    assert regional.enqueue(hint, config)
    assert not regional.enqueue(hint, config)
    assert send.call_count == 2
    assert send.call_args.kwargs['args'][1] == ['p']


@pytest.mark.parametrize('sensor,layer', [('landsat', 'landsat'), ('sentinel-2', 's2_harmonized')])
def test_grid_requires_authorized_campaign_and_point(client, store, monkeypatch, sensor, layer):
    from app.core import auth, mongodb

    async def allow(credentials):
        return True

    class Points:
        async def find_one(self, query, projection):
            return store.db.points.find_one(query, projection)

    async def points():
        return Points()

    monkeypatch.setattr(auth, 'verify_super_admin', allow)
    monkeypatch.setattr(mongodb, 'get_points_collection', points)
    publish = Mock(return_value=True)
    monkeypatch.setattr(regional, 'enqueue', publish)
    profile = 'tvi-red' if sensor == 'sentinel-2' else 'landsat-tvi-false'
    access.settings['STAC_PROFILES'] = [profile]
    store.db.campaign.update_one({}, {'$set': {'imagerySource': 'stac', 'imageType': sensor,
                                               'visParams': [profile], 'stacVisualization': 'calibrated'}})
    path = '/stac/grid'
    body = dict(campaign_id='test', point_id='p', layer=layer)
    creds = ('admin', 'test')
    assert client.post(path, json=body).status_code == 401
    assert client.post(path, auth=creds, json=dict(body, campaign_id='other')).status_code == 403
    assert client.post(path, auth=creds, json=dict(body, point_id='other')).status_code == 404
    wrong = 'landsat' if sensor == 'sentinel-2' else 's2_harmonized'
    assert client.post(path, auth=creds, json=dict(body, layer=wrong)).status_code == 409
    publish.assert_not_called()
    response = client.post(path, auth=creds, json=body)
    assert response.status_code == 200
    assert response.json() == dict(campaign='test', mode='calibrated', years=[2020], zoom=18,
                                   profile=profile, profiles=[profile], point=dict(lat=-16, lon=-49),
                                   preparation='queued')
    publish.assert_called_once()
    publish.side_effect = OSError()
    assert client.post(path, auth=creds, json=body).json()['preparation'] == 'unavailable'
    access.settings['STAC_AWS_FALLBACK'] = True
    assert client.post(path, auth=creds, json=body).status_code == 409
