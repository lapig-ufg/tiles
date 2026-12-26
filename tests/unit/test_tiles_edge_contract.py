from scripts.tiles_edge_contract import CONTRACT, build, dump


def test_contrato_do_tiles_edge_esta_atualizado():
    """Se falhar: rode `python scripts/tiles_edge_contract.py` e ajuste o tiles-edge."""
    assert CONTRACT.read_text(encoding='utf-8') == dump(build())
