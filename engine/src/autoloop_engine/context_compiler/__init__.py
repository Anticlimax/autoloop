"""Role-scoped context compilation and product framing gates."""

from .compiler import (
    DEFAULT_RULES,
    CompiledContextPacket,
    ContextRole,
    ContextRules,
    compile_context,
)
from .framing import (
    DeliveryTier,
    FramingFinding,
    FramingVerdict,
    ProductFraming,
    validate_product_framing,
)

__all__ = [
    "DEFAULT_RULES",
    "CompiledContextPacket",
    "ContextRole",
    "ContextRules",
    "DeliveryTier",
    "FramingFinding",
    "FramingVerdict",
    "ProductFraming",
    "compile_context",
    "validate_product_framing",
]
