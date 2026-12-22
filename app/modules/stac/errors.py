class Unavailable(RuntimeError):
    def __init__(self, retry_after=30):
        self.retry_after = retry_after
        super().__init__('Origem STAC indisponível')


class Deferred(Unavailable):
    pass


class Missing(RuntimeError):
    pass


class NoData(RuntimeError):
    pass


class Prepare(Deferred):
    pass
