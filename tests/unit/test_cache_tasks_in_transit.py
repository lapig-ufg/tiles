import inspect

import pytest

import app.tasks.cache_operations as operations

CALLS = {
    'cache_campaign': ('c1',),
    'cache_point': ('p1',),
    'cache_point_batch': (['p1'], 'c1'),
    'cache_warm_tile': (1, 2, 3, 'landsat', 'WET', 2020, 0, 'landsat-tvi-false'),
}


@pytest.mark.parametrize('name', CALLS)
def test_message_published_by_the_previous_version_still_binds(name):
    parameter = inspect.signature(getattr(operations, name).run).parameters.get('tvi_campaign_id')
    assert parameter is not None and parameter.default is None


@pytest.mark.parametrize('name', CALLS)
def test_message_naming_a_tvi_campaign_is_refused_without_generating(name, monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError('a tarefa recusada não pode abrir o cache nem o banco')

    monkeypatch.setattr(operations, 'SyncTileCache', unexpected)
    monkeypatch.setattr(operations, 'connect_to_mongo', unexpected)
    monkeypatch.setattr(operations.cache_point, 'apply_async', unexpected)

    result = getattr(operations, name).run(*CALLS[name], tvi_campaign_id='c1')

    assert result['status'] == 'error'
