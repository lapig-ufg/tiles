"""
Authentication middleware for TVI cache management endpoints
"""
import hashlib
import hmac
import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Depends, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.core.config import logger
from app.core.mongodb import get_users_collection
from app.v2.gateway import principal


def from_foreign_page(headers) -> bool:
    """Indica se o navegador disparou a chamada a partir de uma página de outra origem.

    O navegador reenvia sozinho a credencial Basic guardada; sem esta conferência, qualquer site aberto
    por um administrador acionaria as rotas administrativas. Clientes de servidor não enviam esses cabeçalhos.
    """
    site = headers.get("sec-fetch-site")
    if site:
        return site not in ("same-origin", "none")
    origin = headers.get("origin")
    return origin is not None and urlsplit(origin).netloc != headers.get("host")


class SameOriginBasic(HTTPBasic):
    async def __call__(self, request: Request):
        if from_foreign_page(request.headers):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-origin administration is not allowed")
        return await super().__call__(request)


security = SameOriginBasic()
_SHA256 = re.compile(r"[0-9a-f]{64}")


def password_matches(stored, given: str) -> bool:
    """Confere a senha com o registro legado, em texto puro ou SHA-256.

    Conta sem senha nunca autentica, e um resumo gravado não vale como a própria senha.
    """
    if not isinstance(stored, str) or not stored or not given:
        return False
    if _SHA256.fullmatch(stored.lower()):
        return hmac.compare_digest(stored.lower(), hashlib.sha256(given.encode()).hexdigest())
    return hmac.compare_digest(stored.encode(), given.encode())


async def verify_super_admin(credentials: HTTPBasicCredentials = Depends(security)):
    """
    Verify if user has super-admin role
    """
    try:
        users_collection = await get_users_collection()
        
        # Find users by username (pode haver múltiplos)
        users_cursor = users_collection.find({"username": credentials.username, "active": {"$ne": False}})
        users_list = await users_cursor.to_list(length=None)
        
        if not users_list:
            logger.warning("Authentication failed: unknown user")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials",
                headers={"WWW-Authenticate": "Basic"},
            )
        
        # Tentar autenticar com cada usuário encontrado
        authenticated_user = None
        for user in users_list:
            if password_matches(user.get("password"), credentials.password):
                authenticated_user = user
                break
        
        if not authenticated_user:
            logger.warning("Authentication failed: invalid password")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials",
                headers={"WWW-Authenticate": "Basic"},
            )
        
        # Check role
        user_role = authenticated_user.get("role")
        user_type = authenticated_user.get("type")
        
        if user_role != "super-admin" and user_type != "admin":
            logger.warning("Authorization failed: super-admin role required")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super-admin role required",
            )
        
        return authenticated_user
        
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error during authentication: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service error"
        )

async def verify_admin(request: Request):
    identity = principal(request)
    if identity is not None:
        if not identity.admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Super-admin role required")
        return {"_id": identity.subject, "role": "super-admin"}
    return await verify_super_admin(await security(request))


# Dependency for protected endpoints
SuperAdminRequired = Depends(verify_admin)
