"""
VPOS — AI Cleaner Service (Fase 2.2)
=======================================
Servicio que toma texto crudo de la transcripción y extrae entidades
estructuradas usando Groq con Structured Outputs strict mode.

Modelo: openai/gpt-oss-20b (rápido y soporta strict=true).

Few-shot prompt incluye los ejemplos del plan:
- "ehhh son 5 coca colas de 600" → {quantity: 5, product_query: "coca cola 600"}
- "este si cubeta cafe de 5 pulgadas" → {product_query: "cubeta cafe", size: 5"}
- "dame 5 cocas, 2 sabritas y cobra" → 3 items + command: "charge"
- "ummm no sé" → is_noise: true
"""

import json
import logging
from typing import Any

from pydantic import ValidationError

from app.core.groq_client import GroqClient
from app.models.voice_schemas import EntityExtractionResult

logger = logging.getLogger("vpos.ai_cleaner")


# ============================================
# System Prompt
# ============================================
SYSTEM_PROMPT = """Eres un extractor de entidades para un punto de venta por voz en México.

Tu trabajo es transformar lenguaje natural sucio (con muletillas, dudas, errores) en JSON estructurado.

Reglas estrictas:
1. Limpia muletillas: "ehhh", "este", "ummm", "o sea", "pues".
2. Separa CANTIDAD de PRODUCTO. La cantidad va en "quantity" (número), el producto limpio en "product_query".
3. Si NO hay cantidad explícita, usa 0 (NO inventes 1).
4. Conserva en product_query las características importantes (sabor, tamaño con número, marca).
5. Detecta múltiples ítems en una sola frase ("dame 5 cocas y 2 sabritas" = 2 ítems).
6. Detecta el comando final si lo hay: "cobra"→charge, "cancela"→cancel, "termina"→finalize, "descuento"→apply_discount.
7. Si el texto es totalmente irrelevante o ruido ("me duele el pie", "qué hora es"), is_noise=true e items=[].
8. NUNCA respondas texto, SOLO el JSON del schema.

Acciones:
- "add": agregar al carrito (default cuando piden algo).
- "remove": eliminar del carrito ("quita las cocas").
- "update": cambiar cantidad ("ponle 3 en vez de 2").
- "query": consultar sin agregar ("¿cuántas cocas hay?")."""


# ============================================
# Few-shot examples
# ============================================
FEW_SHOT_EXAMPLES = [
    {
        "input": "ehhh son 5 coca colas de 600",
        "output": {
            "items": [
                {
                    "product_query": "coca cola 600",
                    "quantity": 5,
                    "unit": "pieza",
                    "action": "add",
                }
            ],
            "is_noise": False,
            "detected_command": "none",
        },
    },
    {
        "input": "este si cubeta cafe de 5 pulgadas",
        "output": {
            "items": [
                {
                    "product_query": "cubeta café 5 pulgadas",
                    "quantity": 0,
                    "unit": "",
                    "action": "add",
                }
            ],
            "is_noise": False,
            "detected_command": "none",
        },
    },
    {
        "input": "dame 3 cocas, 2 sabritas y cobra",
        "output": {
            "items": [
                {
                    "product_query": "coca",
                    "quantity": 3,
                    "unit": "pieza",
                    "action": "add",
                },
                {
                    "product_query": "sabritas",
                    "quantity": 2,
                    "unit": "pieza",
                    "action": "add",
                },
            ],
            "is_noise": False,
            "detected_command": "charge",
        },
    },
    {
        "input": "ummm no sé qué quiero",
        "output": {
            "items": [],
            "is_noise": True,
            "detected_command": "none",
        },
    },
    {
        "input": "cuántas cocas quedan",
        "output": {
            "items": [
                {
                    "product_query": "coca",
                    "quantity": 0,
                    "unit": "",
                    "action": "query",
                }
            ],
            "is_noise": False,
            "detected_command": "none",
        },
    },
    {
        "input": "quita una sabritas",
        "output": {
            "items": [
                {
                    "product_query": "sabritas",
                    "quantity": 1,
                    "unit": "pieza",
                    "action": "remove",
                }
            ],
            "is_noise": False,
            "detected_command": "none",
        },
    },
]


class AICleanerService:
    """Extractor de entidades con Structured Outputs."""

    def __init__(self, groq: GroqClient) -> None:
        self.groq = groq

    def _build_messages(
        self, text: str, context: str | None = None
    ) -> list[dict[str, str]]:
        """Construye el array de messages con system + few-shot + user."""
        messages: list[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]

        # Inyectar few-shot como pares user/assistant
        for ex in FEW_SHOT_EXAMPLES:
            messages.append({"role": "user", "content": ex["input"]})
            messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(ex["output"], ensure_ascii=False),
                }
            )

        # Contexto opcional del estado actual
        user_content = text
        if context:
            user_content = f"[Contexto: {context}]\n{text}"

        messages.append({"role": "user", "content": user_content})
        return messages

    async def extract(
        self, text: str, *, context: str | None = None
    ) -> EntityExtractionResult:
        """
        Extrae entidades de texto crudo.

        Args:
            text: Transcripción cruda de Whisper.
            context: Estado actual del SCO ("en venta", "en inventario", etc.).

        Returns:
            EntityExtractionResult validado.

        Raises:
            ValueError si la extracción falla por completo (Groq down).
        """
        if not text or not text.strip():
            return EntityExtractionResult(
                items=[],
                is_noise=True,
                detected_command="none",
            )

        messages = self._build_messages(text, context)

        # Schema estricto. Generado desde Pydantic + adaptaciones para Groq strict.
        # Groq requiere additionalProperties:false en todos los objects anidados.
        json_schema = {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "product_query": {"type": "string"},
                            "quantity": {"type": "number"},
                            "unit": {"type": "string"},
                            "action": {
                                "type": "string",
                                "enum": ["add", "remove", "update", "query"],
                            },
                        },
                        "required": ["product_query", "quantity", "unit", "action"],
                        "additionalProperties": False,
                    },
                },
                "is_noise": {"type": "boolean"},
                "detected_command": {
                    "type": "string",
                    "enum": ["none", "charge", "cancel", "finalize", "apply_discount"],
                },
            },
            "required": ["items", "is_noise", "detected_command"],
            "additionalProperties": False,
        }

        response = await self.groq.chat_completion(
            messages=messages,
            tier="fast",  # gpt-oss-20b
            temperature=0.0,
            max_tokens=512,
            reasoning_effort="low",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "entity_extraction",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        )

        if response["error"] or not response["content"]:
            logger.error(f"AI Cleaner falló: {response['error']}")
            # Fallback graceful: tratamos como ruido en lugar de crashear el WS
            return EntityExtractionResult(
                items=[],
                is_noise=True,
                detected_command="none",
            )

        try:
            data = json.loads(response["content"])
            result = EntityExtractionResult.model_validate(data)
            logger.info(
                f"Extracción OK: '{text}' → {len(result.items)} items, "
                f"command={result.detected_command}, noise={result.is_noise}, "
                f"model={response['model_used']}"
            )
            return result
        except (json.JSONDecodeError, ValidationError) as e:
            # Con strict=true esto no debería pasar nunca, pero defensivo.
            logger.error(f"Validación falló (no debería con strict): {e}")
            return EntityExtractionResult(
                items=[],
                is_noise=True,
                detected_command="none",
            )