"""
MongoDB models for visualization parameters
"""
import re
from datetime import datetime
from typing import Annotated, List, Optional, Dict, Any, Union, Literal

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

# O nome compõe a chave das imagens guardadas e chega pela URL de cada bloco.
VISPARAM_PATTERN = re.compile(r"[\w .-]{1,100}")


def valid_name(name: str) -> str:
    """O padrão do Pydantic usa outro motor, que aceita acentos separados da letra."""
    if not VISPARAM_PATTERN.fullmatch(name):
        raise ValueError("Invalid name")
    return name


VisParamName = Annotated[str, AfterValidator(valid_name)]


class BandConfig(BaseModel):
    """Configuration for band selection and mapping"""
    original_bands: List[str] = Field(..., description="Original band names (e.g., B4, B8A)")
    mapped_bands: Optional[List[str]] = Field(None, description="Mapped band names (e.g., RED, SWIR1)")


class IndexConfig(BaseModel):
    """Single band derived from two input bands and rendered with a palette"""
    type: Literal["normalized_difference"] = Field(..., description="Index formula")
    bands: List[str] = Field(..., min_length=2, max_length=2,
                             description="Input bands in formula order (e.g., [NIR, RED])")
    name: str = Field("NDVI", description="Name of the derived band")


class VisParam(BaseModel):
    """Visualization parameters for a single configuration"""
    bands: List[str] = Field(..., description="Band names that must exist in the image")
    min: Union[str, List[float]] = Field(..., description="Minimum values for each band")
    max: Union[str, List[float]] = Field(..., description="Maximum values for each band")
    gamma: Optional[Union[str, float, List[float]]] = Field(None, description="Gamma correction value(s)")
    palette: Optional[List[str]] = Field(None, description="CSS colors for single-band index rendering")
    index: Optional[IndexConfig] = Field(None, description="Derived index rendered instead of the raw bands")

    @field_validator('min', 'max', mode='before')
    @classmethod
    def parse_string_values(cls, v):
        """Convert comma-separated strings to lists"""
        if isinstance(v, str):
            return [float(x.strip()) for x in v.split(',')]
        return v

    @field_validator('gamma', mode='before')
    @classmethod
    def parse_gamma(cls, v):
        """Ensure gamma is numeric"""
        if isinstance(v, str):
            return float(v)
        return v

    @model_validator(mode='after')
    def validate_index(self):
        if self.index is None:
            if self.palette is not None:
                raise ValueError("palette requires index")
            return self
        missing = [b for b in self.index.bands if b not in self.bands]
        if missing:
            raise ValueError(f"index bands {missing} must be listed in bands")
        for key in ("min", "max"):
            values = getattr(self, key)
            if isinstance(values, list) and len(values) != 1:
                raise ValueError(f"{key} must have a single value when index is set")
        return self


class SatelliteVisParam(BaseModel):
    """Visualization parameters for a specific satellite/collection"""
    collection_id: str = Field(..., description="Satellite collection ID (e.g., LANDSAT/LC08/C02/T1_L2)")
    vis_params: VisParam = Field(..., description="Visualization parameters for this collection")


class VisParamDocument(BaseModel):
    """MongoDB document for visualization parameters"""
    id: str = Field(alias="_id")
    name: str = Field(..., description="Name of the visualization (e.g., tvi-green, landsat-tvi-true)")
    display_name: str = Field(..., description="Human-readable display name")
    description: Optional[str] = Field(None, description="Description of the visualization")
    category: str = Field(..., description="Category (e.g., sentinel, landsat)")
    
    # For Sentinel-2 style (single config)
    band_config: Optional[BandConfig] = Field(None, description="Band selection configuration")
    vis_params: Optional[VisParam] = Field(None, description="Single visualization parameters")
    
    # For Landsat style (multiple configs per satellite)
    satellite_configs: Optional[List[SatelliteVisParam]] = Field(None, description="Per-satellite configurations")
    
    # Metadata
    tags: List[str] = Field(default_factory=list, description="Tags for filtering")
    active: bool = Field(True, description="Whether this visualization is active")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    
    class Config:
        populate_by_name = True
    
    @field_validator('satellite_configs')
    @classmethod
    def validate_config_type(cls, v, info):
        """Ensure either vis_params or satellite_configs is set, not both"""
        if v and info.data.get('vis_params'):
            raise ValueError("Cannot have both vis_params and satellite_configs")
        if not v and not info.data.get('vis_params'):
            raise ValueError("Must have either vis_params or satellite_configs")
        return v


class LandsatCollectionMapping(BaseModel):
    """Mapping of years to Landsat collections"""
    id: str = Field(default="landsat_collections", alias="_id")
    mappings: List[Dict[str, Any]] = Field(..., description="Year range to collection mappings")
    
    class Config:
        populate_by_name = True


class SentinelCollectionMapping(BaseModel):
    """Mapping and configuration for Sentinel-2 collections"""
    id: str = Field(default="sentinel_collections", alias="_id")
    collections: List[Dict[str, Any]] = Field(..., description="Sentinel-2 collection configurations")
    default_collection: str = Field("COPERNICUS/S2_HARMONIZED", description="Default collection to use")
    cloud_filter_params: Dict[str, Any] = Field(
        default_factory=lambda: {
            "max_cloud_coverage": 20,
            "use_cloud_score": True,
            "cloud_score_threshold": 0.5
        },
        description="Cloud filtering parameters"
    )
    
    class Config:
        populate_by_name = True