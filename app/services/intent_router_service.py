"""
VPOS — Intent Router (Fase 2.3 — Nivel 4)
============================================
Clasificador semántico que se invoca SOLO cuando los niveles 1-3 del frontend
(estado activo, navegación, comandos fijos) no resuelven la intención.

Devuelve una de 5 categorías:
- TRANSACTION_SALE: ventas (agregar, quitar, cobrar)
- INVENTORY_OP: inventario (conteos, ajustes, mermas)
- BUSINESS_INTEL: consultas analíticas (¿cuánto vendí?)
- NAVIGATION: cambio de pantalla/módulo
- UNKNOWN: nivel 5, ruido

Cachea resultados en Redis por 5 minutos para evitar duplicar tokens
en frases repetidas ("cobrar", "cancelar" se dicen muchas veces al día).
"""

import hashlib
import json
import logging

from pydantic import ValidationError

from app.core.groq_client import GroqClient
from app.core.redis_client import RedisClient
from app.models.voice_schemas import IntentClassification

logger = logging.getLogger("vpos.intent_router")

CACHE_TTL_SECONDS = 300  # 5 min

SYSTEM_PROMPT = """Eres un clasificador de intenciones para un punto de venta por voz.

Categorías:
- TRANSACTION_SALE: agregar productos, quitar productos, cobrar, aplicar descuento, cancelar venta, finalizar venta, métodos de pago.
- INVENTORY_OP: contar inventario, ajustar stock, registrar merma, recepcionar mercancía, escaneo rápido.
- BUSINESS_INTEL: preguntas sobre ventas, márgenes, productos más vendidos, reportes, estadísticas.
- NAVIGATION: cambiar de pantalla, ir a un módulo, abrir/cerrar algo, regresar.
- UNKNOWN: cualquier cosa irrelevante, ruido, charlas no relacionadas.

Reglas:
1. Si la frase tiene número + producto → casi siempre TRANSACTION_SALE.
2. Si tiene palabras como "cuánto", "cuánta", "cuál", "reporte" → BUSINESS_INTEL.
3. Si menciona "contar", "auditar", "checar stock" → INVENTORY_OP.
4. Si dice "ve a", "abre", "muéstrame el módulo" → NAVIGATION.
5. La confianza debe ser realista: 0.95+ solo si es inequívoco."""


FEW_SHOT = [
    ("agrega dos cocas", "TRANSACTION_SALE", 0.98),
    ("cuántas sabritas quedan", "INVENTORY_OP", 0.92),
    ("cuánto vendí hoy", "BUSINESS_INTEL", 0.97),
    ("ir a inventario", "NAVIGATION", 0.99),
    ("me duele el pie", "UNKNOWN", 0.99),
    ("cobrar", "TRANSACTION_SALE", 0.98),
    ("cuál es el margen de la coca", "BUSINESS_INTEL", 0.95),
]


class IntentRouterService:
    def __init__(self, groq: GroqClient, redis: RedisClient) -> None:
        self.groq = groq
        self.redis = redis

    def _cache_key(self, text: str) -> str:
        h = hashlib.sha1(text.strip().lower().encode()).hexdigest()[:12]
        return f"intent:{h}"

    async def classify(self, text: str) -> IntentClassification:
        """
        Clasifica la intención. Cachea por 5 min.

        Args:
            text: Texto crudo o limpiado.

        Returns:
            IntentClassification con intent, confidence y reasoning.
        """
        if not text or not text.strip():
            return IntentClassification(
                intent="UNKNOWN",
                confidence=1.0,
                reasoning="Texto vacío",
            )

        # Cache check
        cache_key = self._cache_key(text)
        cached = await self.redis.get(cache_key)
        if cached:
            try:
                data = json.loads(cached)
                logger.debug(f"Intent cache HIT: '{text}' → {data['intent']}")
                return IntentClassification.model_validate(data)
            except Exception:
                pass  # Cache corrupto, ignorar

        # Construir messages con few-shot
        messages: list[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]
        for ex_text, ex_intent, ex_conf in FEW_SHOT:
            messages.append({"role": "user", "content": ex_text})
            messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "intent": ex_intent,
                            "confidence": ex_conf,
                            "reasoning": f"Clasificado como {ex_intent}",
                        }
                    ),
                }
            )
        messages.append({"role": "user", "content": text})

        json_schema = {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": [
                        "TRANSACTION_SALE",
                        "INVENTORY_OP",
                        "BUSINESS_INTEL",
                        "NAVIGATION",
                        "UNKNOWN",
                    ],
                },
                "confidence": {"type": "number"},
                "reasoning": {"type": "string"},
            },
            "required": ["intent", "confidence", "reasoning"],
            "additionalProperties": False,
        }

        response = await self.groq.chat_completion(
            messages=messages,
            tier="fast",
            temperature=0.0,
            max_tokens=200,
            reasoning_effort="low",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "intent_classification",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        )

        if response["error"] or not response["content"]:
            logger.error(f"Intent routing falló: {response['error']}")
            return IntentClassification(
                intent="UNKNOWN",
                confidence=0.0,
                reasoning=f"Error de clasificación: {response['error']}",
            )

        try:
            data = json.loads(response["content"])
            result = IntentClassification.model_validate(data)

            # Cachear
            await self.redis.set(
                cache_key, json.dumps(data), ttl_seconds=CACHE_TTL_SECONDS
            )

            logger.info(
                f"Intent: '{text}' → {result.intent} ({result.confidence:.2f})"
            )
            return result
        except (json.JSONDecodeError, ValidationError) as e:
            logger.error(f"Validación intent falló: {e}")
            return IntentClassification(
                intent="UNKNOWN",
                confidence=0.0,
                reasoning="Error parseando respuesta",
            )