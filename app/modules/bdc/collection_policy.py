import re


CMASK_COLLECTIONS = frozenset({
    'CB4-WFI-L4-SR-1', 'CB4-MUX-L4-SR-1', 'CB4A-WFI-L4-SR-1', 'CB4A-MUX-L4-SR-1',
})
_CBERS_ID = re.compile(r'(?:(?:CB\d[A-Z]?|CBERS\d?)-|mosaic-cbers\d[a-z]?-)[A-Za-z0-9_-]+', re.ASCII)


def is_cbers(collection):
    return isinstance(collection, str) and len(collection) <= 180 and _CBERS_ID.fullmatch(collection) is not None


def supports_criterion(collection, criterion):
    if collection in ('landsat-2', 'S2_L2A-1'):
        return criterion in ('cloud', 'unusable')
    return is_cbers(collection) and (criterion == 'catalog_cloud' or
                                     criterion == 'cloud' and collection in CMASK_COLLECTIONS)
