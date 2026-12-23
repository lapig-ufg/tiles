import pytest

from app.modules.inspace import render

DATES = {'dtStart': '2020-06-01', 'dtEnd': '2020-10-30'}
LANDSAT = {'bands': ['SR_B5', 'SR_B6', 'SR_B4'], 'min': [0.05, 0.05, 0.03], 'max': '0.6,0.55,0.3', 'gamma': 1.2}
SENTINEL = {'select': (['B4', 'B8A', 'B11'], ['RED', 'NIR', 'SWIR1']),
            'visparam': {'bands': ['NIR', 'SWIR1', 'RED'], 'min': '600, 700, 400', 'max': '4300, 5400, 2800'}}


class Node:
    """Registra a expressão montada, no lugar do cliente do Earth Engine."""

    def __init__(self, name, receiver=None, arguments=(), options=None):
        self.name, self.receiver, self.arguments, self.options = name, receiver, arguments, options or {}

    def __getattr__(self, name):
        return Node(name, self)

    def __call__(self, *arguments, **options):
        if self.name == 'map' and callable(arguments[0]):
            arguments = (arguments[0](Node('item')),)
        return Node(self.name + '()', self.receiver, arguments, options)

    def walk(self):
        yield self
        for value in (self.receiver, *self.arguments, *self.options.values()):
            for item in value if isinstance(value, (list, tuple)) else [value]:
                if isinstance(item, Node):
                    yield from item.walk()

    def calls(self, name):
        return list({id(node): node for node in self.walk() if node.name == name + '()'}.values())

    def has(self, name):
        return bool(self.calls(name))


@pytest.fixture(autouse=True)
def recorder(monkeypatch):
    monkeypatch.setattr(render, 'ee', Node('ee'))
    monkeypatch.setattr(render, 'get_landsat_collection', lambda year: f'LANDSAT/{year}')
    monkeypatch.setattr(render, 'scale_landsat', lambda image: image.scaled())
    monkeypatch.setattr(render, 'ordered_landsat_images', lambda *args: Node('ordered()', None, args))
    monkeypatch.setattr(render, 'build_landsat_image', lambda *args: Node('mosaic_atual()', None, args))


def build(layer='landsat', vis=LANDSAT, **options):
    options.setdefault('dates', DATES)
    return render.render(layer, Node('region'), Node('point'), 4000, vis, **options)


def shown(image):
    """Imagem que recebe o contraste, sem o ramo das estatísticas."""
    node, = image.calls('visualize')
    # visualize <- divide <- subtract (contraste) <- divide <- subtract <- select (escala da visualização)
    for _ in range(6):
        node = node.receiver
    return node


def limits(image):
    return sorted({node.arguments for node in image.calls('limit')}, reverse=True)


def statistics(image):
    reduced, = image.calls('reduceRegion')
    return reduced


@pytest.mark.parametrize('value, count, expected', [
    ('600, 700, 400', 3, [600, 700, 400]), ([0.05, 0.6], 2, [0.05, 0.6]), (1.2, 3, [1.2] * 3),
    ('0.3', 3, [0.3] * 3), (None, 3, None),
])
def test_limites_aceitam_as_formas_gravadas_nas_visualizacoes(value, count, expected):
    assert render.numbers(value, count) == expected


def test_mediana_do_landsat_usa_a_colecao_do_ano_sem_nuvem():
    image = build()
    collection, = [node for node in image.calls('ImageCollection') if node.arguments == ('LANDSAT/2020',)][:1]
    assert collection.arguments == ('LANDSAT/2020',)
    assert image.has('median') and image.has('bitwiseAnd')
    assert limits(image) == [(render.POINT_SCENES, 'CLOUD_COVER'),
                             (render.MAX_SCENES - render.POINT_SCENES, 'CLOUD_COVER')]
    mask, = {node.arguments for node in image.calls('bitwiseAnd')}
    assert mask == (0b11010,)


def test_contraste_vem_dos_pixels_sem_nuvem_e_e_comum_as_tres_bandas():
    image = build()
    reduced = statistics(image)
    assert reduced.receiver.has('updateMask')
    assert reduced.options['reducer'].arguments == ([2, 98],)
    assert reduced.options['scale'] == max(30, 8000 / render.STATS_SIDE)
    stretched, = image.calls('visualize')
    assert stretched.options == {'bands': LANDSAT['bands'], 'min': 0, 'max': 1, 'gamma': [1.2] * 3}
    assert {node.name for node in image.walk() if node.name in ('min()', 'max()')} == {'min()', 'max()'}


def test_melhor_cena_aparece_com_a_nuvem_e_contrasta_sem_ela():
    image = build(composite='BEST_IMAGE')
    assert not shown(image).has('updateMask') or all(
        node.arguments == (0,) for node in shown(image).calls('updateMask'))
    assert any(node.arguments != (0,) for node in statistics(image).receiver.calls('updateMask'))
    assert image.has('ordered') and not image.has('median')
    assert [node.arguments for node in image.calls('sort')][0] == ('CLOUD_COVER',)


def covers_point(node):
    return node.name == 'filterBounds()' and [item.name for item in node.arguments] == ['point']


@pytest.mark.parametrize('layer, vis', [('landsat', LANDSAT), ('s2_harmonized', SENTINEL)])
def test_mediana_prioriza_as_cenas_que_cobrem_o_ponto(layer, vis):
    image = build(layer, vis)
    covering, around = sorted(image.calls('limit'), key=lambda node: -node.arguments[0])
    assert covers_point(covering.receiver)
    rest = around.receiver
    assert rest.name == 'filter()' and rest.arguments[0].name == 'Not()'
    assert [item.name for item in rest.arguments[0].receiver.arguments] == ['point']
    assert covering.receiver.receiver is rest.receiver
    assert sum(node.arguments[0] for node in (covering, around)) == render.MAX_SCENES


def test_melhor_cena_e_escolhida_entre_as_que_cobrem_o_ponto():
    image = build(composite='BEST_IMAGE')
    sort, = image.calls('sort')
    assert covers_point(sort.receiver)


def test_mosaico_e_o_mesmo_do_provider_atual():
    image = build(composite='MOSAIC')
    mosaic, = image.calls('mosaic_atual')
    assert mosaic.arguments[1:] == (DATES, LANDSAT, 'LANDSAT/2020', 'MOSAIC')


def test_cena_do_landsat_nao_consulta_o_periodo():
    image = build(image_id='LANDSAT/LC08/C02/T1_L2/LC08_222071_20200704', dates=None)
    assert not image.has('filterDate') and not image.has('median')
    assert any(node.arguments == ('LANDSAT/LC08/C02/T1_L2/LC08_222071_20200704',) for node in image.calls('Image'))
    assert statistics(image).receiver.has('bitwiseAnd') and not shown(image).has('bitwiseAnd')


def test_sentinel_usa_a_colecao_atual_e_a_probabilidade_de_nuvem():
    image = build('s2_harmonized', SENTINEL)
    collections = {node.arguments[0] for node in image.calls('ImageCollection') if isinstance(node.arguments[0], str)}
    assert collections == {'COPERNICUS/S2_HARMONIZED', 'COPERNICUS/S2_CLOUD_PROBABILITY'}
    assert limits(image) == [(render.POINT_SCENES, 'CLOUDY_PIXEL_PERCENTAGE'),
                             (render.MAX_SCENES - render.POINT_SCENES, 'CLOUDY_PIXEL_PERCENTAGE')]
    # A ligação com a probabilidade de nuvem vem antes da união, que troca o identificador das cenas.
    assert all(node.receiver.name == 'limit()' for node in image.calls('linkCollection'))
    assert {node.arguments for node in image.calls('lte')} == {(render.MAX_CLOUD_PROBABILITY,)}
    assert {node.arguments for node in image.calls('unmask')} == {(0,)}
    assert statistics(image).options['scale'] == max(10, 8000 / render.STATS_SIDE)


def test_cena_do_sentinel_aparece_inteira():
    image = build('s2_harmonized', SENTINEL, image_id='COPERNICUS/S2_HARMONIZED/20200704T133231_X', dates=None)
    assert not shown(image).has('updateMask') and statistics(image).receiver.has('updateMask')


def test_indice_com_paleta_mantem_os_limites_fixos(monkeypatch):
    seen = {}

    def resolve(image, vis):
        seen['vis'] = vis
        return Node('indice'), {'bands': ['NDVI'], 'min': '-0.2', 'max': 0.9, 'palette': ['red', 'green']}

    monkeypatch.setattr(render, 'resolve_visualization', resolve)
    vis = dict(LANDSAT, index={'type': 'normalized_difference', 'bands': ['SR_B5', 'SR_B4']}, palette=['red', 'green'])
    image = build(vis=vis)
    assert not image.has('reduceRegion')
    assert image.options == {'bands': ['NDVI'], 'min': [-0.2], 'max': [0.9], 'palette': ['red', 'green']}
    assert seen['vis'] is vis


def test_miniatura_sai_na_projecao_das_pecas():
    from app.modules.inspace.window import Window
    window = Window.around(-49, -16, 4000, 30)
    url = render.thumbnail_url(Node('imagem'), window)
    parameters, = url.arguments
    assert parameters['dimensions'] == [512, 512] and parameters['crs'] == 'EPSG:3857'
    assert parameters['format'] == 'png'
    assert parameters['region'].arguments == (window.bounds, 'EPSG:3857', False)
