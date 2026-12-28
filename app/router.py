from .api import layers, timeseries, timeseries_ndwi, tile_aggregation, cache, cache_presence, vis_params, capabilities, tasks, admin, imagery, gee_admin, explore, tile_grant, campaign


def created_routes(app):
    from .api.tvi_profiles import router as profiles_router
    app.include_router(profiles_router, include_in_schema=False)
    from .api.offline_cache import router as offline_router
    app.include_router(offline_router, tags=["Campaign Offline Cache"], include_in_schema=False)
    from .modules.bdc.router import router as bdc_router

    app.include_router(bdc_router, prefix="/api/bdc", tags=["BDC"])

    # Só a conta de serviço - OCULTA DA DOCUMENTAÇÃO
    from .modules.cog.router import router as cog_router
    app.include_router(cog_router, prefix="/api/cog", include_in_schema=False)

    app.include_router(layers.router, prefix="/api/layers", tags=["Layers"])
    app.include_router(imagery.router, prefix="/api/imagery", tags=["Imagery"])
    app.include_router(timeseries.router, prefix="/api/timeseries", tags=["Timeseries"])
    app.include_router(timeseries_ndwi.router, prefix="/api/timeseries/ndwi", tags=["Timeseries NDWI"])
    
    # Rota para agregação de tiles - OCULTA DA DOCUMENTAÇÃO
    app.include_router(tile_aggregation.router, prefix="/api", tags=["Aggregation"], include_in_schema=False)
    
    # Consulta do tiles-edge - OCULTA DA DOCUMENTAÇÃO
    app.include_router(tile_grant.router, include_in_schema=False)

    # Só a conta de serviço - OCULTA DA DOCUMENTAÇÃO
    app.include_router(explore.router, prefix="/api/explore", include_in_schema=False)
    app.include_router(campaign.router, prefix="/api/campaign", include_in_schema=False)

    # Fora do roteador de cache, que exige super administrador - OCULTA DA DOCUMENTAÇÃO
    app.include_router(cache_presence.router, prefix="/api/cache", include_in_schema=False)

    # Rota unificada para gerenciamento de cache - OCULTA DA DOCUMENTAÇÃO
    app.include_router(cache.router, tags=["Cache Management"], include_in_schema=False)

    # WebSocket de monitoramento de cache (sem autenticação — WebSocket não suporta HTTPBasic)
    app.include_router(cache.ws_router, tags=["Cache WebSocket"], include_in_schema=False)
    
    # Rota para gerenciamento de parâmetros de visualização - OCULTA DA DOCUMENTAÇÃO
    app.include_router(vis_params.router, tags=["Visualization Parameters"], include_in_schema=False)
    
    # Rota para capabilities dinâmicas
    app.include_router(capabilities.router, tags=["Capabilities"])
    
    # Rota para gerenciamento e monitoramento de tasks do Celery - OCULTA DA DOCUMENTAÇÃO
    app.include_router(tasks.router, tags=["Task Management"], include_in_schema=False)
    
    # Rota para administração - OCULTA DA DOCUMENTAÇÃO
    app.include_router(admin.router, tags=["Administration"], include_in_schema=False)

    # Pool de Service Accounts do GEE - OCULTA DA DOCUMENTAÇÃO
    app.include_router(gee_admin.router, tags=["GEE Pool Admin"], include_in_schema=False)

    return app
