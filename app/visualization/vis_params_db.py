"""
MongoDB-based visualization parameters management
Replaces the hardcoded VISPARAMS with database-driven configuration
"""
import asyncio
from typing import Dict, Optional, List, Any, Union

from app.core.config import logger
from app.core.mongodb import get_database
from app.models.vis_params import VisParamDocument, LandsatCollectionMapping
from app.visualization.catalog_config import (
    landsat_collection, landsat_visualization, normalize_visualization, sentinel_visualization,
)


class VisParamsManager:
    """Manager for visualization parameters stored in MongoDB"""
    
    def __init__(self):
        self._cache: Dict[str, VisParamDocument] = {}
        self._landsat_mappings: Optional[LandsatCollectionMapping] = None
        self._initialized = False
        # Formato VISPARAMS derivado de `_cache`; refeito quando o catálogo muda.
        self._visparams_dict: Optional[Dict[str, Dict[str, Any]]] = None
        self._visparams_source: Optional[Dict[str, VisParamDocument]] = None
    
    async def initialize(self):
        """Load all vis params into memory cache"""
        if self._initialized:
            return
        
        try:
            db = get_database()
            if db is None:
                logger.warning("MongoDB database not initialized, using empty vis params cache")
                self._initialized = True
                return
            
            collection = db.vis_params
            
            # Load all active vis params
            cursor = collection.find({
                "active": {"$ne": False},
                "_id": {"$nin": ["landsat_collections", "sentinel_collections"]}
            })
            async for doc in cursor:
                try:
                    # Ensure document has required fields
                    if "name" in doc and doc.get("vis_params") or doc.get("satellite_configs"):
                        self._cache[doc["name"]] = VisParamDocument(**doc)
                except Exception as e:
                    logger.warning(f"Failed to load vis param document {doc.get('_id', 'unknown')}: {e}")
            
            # Load Landsat mappings
            landsat_doc = await collection.find_one({"_id": "landsat_collections"})
            if landsat_doc:
                self._landsat_mappings = LandsatCollectionMapping(**landsat_doc)
            
            self._initialized = True
            logger.info(f"Loaded {len(self._cache)} visualization parameters from MongoDB")
            
        except Exception as e:
            logger.error(f"Failed to initialize VisParamsManager: {e}")
            # Fall back to empty cache if DB is unavailable
            self._initialized = True
    
    async def get_vis_param(self, name: str) -> Optional[VisParamDocument]:
        """Get a specific visualization parameter by name"""
        if not self._initialized:
            await self.initialize()
        
        return self._cache.get(name)
    
    async def get_all_vis_params(self) -> Dict[str, VisParamDocument]:
        """Get all visualization parameters"""
        if not self._initialized:
            await self.initialize()
        
        return self._cache.copy()
    
    async def get_by_category(self, category: str) -> List[VisParamDocument]:
        """Get all vis params for a specific category"""
        if not self._initialized:
            await self.initialize()
        
        return [doc for doc in self._cache.values() if doc.category == category]
    
    def get_landsat_collection(self, year: int) -> str:
        """Get the appropriate Landsat collection for a given year"""
        return landsat_collection(year, self._landsat_mappings)

    async def get_landsat_vis_params(self, vis_type: str, year_or_collection: Union[int, str]) -> Dict[str, Any]:
        """Get Landsat visualization parameters for a specific type and year/collection"""
        if isinstance(year_or_collection, int):
            collection_name = self.get_landsat_collection(year_or_collection)
        else:
            collection_name = year_or_collection
        
        vis_doc = await self.get_vis_param(vis_type)
        return landsat_visualization(vis_doc, collection_name)

    async def get_visparams_dict(self) -> Dict[str, Dict[str, Any]]:
        """Catálogo no formato VISPARAMS, montado uma vez por carga.

        É consultado em toda requisição de tile, inclusive quando o PNG já está em
        cache. O resultado é compartilhado: quem chama não deve alterá-lo.
        """
        if not self._initialized:
            await self.initialize()
        if self._visparams_dict is not None and self._visparams_source is self._cache:
            return self._visparams_dict

        result = {}
        for name, doc in self._cache.items():
            if doc.vis_params:
                result[name] = sentinel_visualization(doc)
            elif doc.satellite_configs:
                # Landsat style
                result[name] = {"visparam": {
                    config.collection_id: normalize_visualization(config.vis_params)
                    for config in doc.satellite_configs
                }}
        self._visparams_dict, self._visparams_source = result, self._cache
        return result

    async def refresh_cache(self):
        """Refresh the cache from database"""
        self._initialized = False
        # Dicionário novo, e não `clear()`: a troca de objeto invalida o formato derivado.
        self._cache = {}
        await self.initialize()


# Global instance
vis_params_manager = VisParamsManager()


# Compatibility functions to match existing API
async def get_visparams_dict() -> Dict[str, Dict[str, Any]]:
    """
    Get VISPARAMS-style dictionary for backward compatibility
    Returns the same structure as the original VISPARAMS constant
    """
    return await vis_params_manager.get_visparams_dict()


def get_landsat_collection(year: int) -> str:
    """Synchronous wrapper for get_landsat_collection"""
    return vis_params_manager.get_landsat_collection(year)


async def get_landsat_vis_params_async(vis_type: str, year_or_collection: Union[int, str]) -> Dict[str, Any]:
    """Async version of get_landsat_vis_params"""
    return await vis_params_manager.get_landsat_vis_params(vis_type, year_or_collection)


def get_landsat_vis_params(vis_type: str, year_or_collection: Union[int, str]) -> Dict[str, Any]:
    """Synchronous wrapper for backward compatibility"""
    loop = asyncio.get_event_loop()
    if loop.is_running():
        # If called from async context, create a task
        future = asyncio.ensure_future(get_landsat_vis_params_async(vis_type, year_or_collection))
        return loop.run_until_complete(future)
    else:
        # If called from sync context
        return loop.run_until_complete(get_landsat_vis_params_async(vis_type, year_or_collection))


def generate_landsat_list(start_year: int, end_year: int) -> List[tuple]:
    """Generate list of (year, collection) tuples for a date range"""
    landsat_list = []
    for year in range(start_year, end_year + 1):
        collection = get_landsat_collection(year)
        landsat_list.append((year, collection))
    return landsat_list
