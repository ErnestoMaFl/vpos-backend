"""
VPOS API — WebSocket de Voz (Fase 2.4)
==========================================
WebSocket conectado al voice pipeline completo.

Protocolo C2S:
- TEXT_COMMAND: {text: str, context?: str} → Pipeline con texto directo
- AUDIO_START: {context?: str} → Inicia un nuevo turno de audio
- AUDIO_CHUNK: bytes binarios → Acumula chunks del turno actual
- AUDIO_END: {} → Finaliza turno, procesa y responde
- INTERRUPT_SIGNAL: cancela procesamiento activo
- PING: keep-alive

Protocolo S2C:
- CONNECTED: handshake
- COMMAND_RESULT: resultado del pipeline (VoicePipelineResult)
- ERROR: error con code + message
- PONG: respuesta a PING

Nota: en esta fase el store_id viene del .env del cliente (VITE_STORE_ID).
En Fase 7 se extrae del JWT del handshake.
"""

import logging
import os
from datetime import datetime

import orjson
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.dependencies import get_voice_pipeline_service
from app.models.schemas import WSClientMessage, WSServerMessage

router = APIRouter()
logger = logging.getLogger("vpos.ws")

# Tamaño máximo por turno de audio (~5MB = ~5 minutos a 16kbps)
MAX_AUDIO_BYTES = 5 * 1024 * 1024


@router.websocket("/ws/voice")
async def voice_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    connection_id = f"conn_{id(websocket)}"

    # Buffer de audio del turno activo
    audio_buffer: bytearray = bytearray()
    audio_context: str | None = None
    audio_in_progress: bool = False

    # Store ID temporal (Fase 7: del JWT)
    # En Fase 2 lo permitimos vía query param o usamos el default del backend.
    store_id = websocket.query_params.get("store_id") or os.getenv(
        "DEFAULT_STORE_ID", ""
    )

    logger.info(f"WS conectado: {connection_id} (store_id={store_id[:8]}...)")

    # Bienvenida
    welcome = WSServerMessage(
        event="CONNECTED",
        payload={
            "connection_id": connection_id,
            "protocol_version": "0.2.0",
            "audio_enabled": True,
        },
    )
    await websocket.send_text(orjson.dumps(welcome.model_dump()).decode())

    pipeline = get_voice_pipeline_service()

    try:
        while True:
            # Recibimos genérico (texto o binario)
            raw = await websocket.receive()

            # Binario → chunk de audio
            if "bytes" in raw and raw["bytes"]:
                if not audio_in_progress:
                    await _send_error(
                        websocket,
                        "AUDIO_WITHOUT_START",
                        "Recibido audio sin AUDIO_START previo",
                    )
                    continue

                if len(audio_buffer) + len(raw["bytes"]) > MAX_AUDIO_BYTES:
                    await _send_error(
                        websocket,
                        "AUDIO_TOO_LARGE",
                        f"Audio excede {MAX_AUDIO_BYTES} bytes",
                    )
                    audio_buffer.clear()
                    audio_in_progress = False
                    continue

                audio_buffer.extend(raw["bytes"])
                continue

            # Texto → mensaje de control JSON
            text = raw.get("text")
            if not text:
                continue

            try:
                data = orjson.loads(text)
                message = WSClientMessage(**data)
            except Exception as e:
                await _send_error(
                    websocket, "INVALID_MESSAGE", f"Formato inválido: {e}"
                )
                continue

            # =============================================
            # Router de eventos
            # =============================================
            if message.event == "TEXT_COMMAND":
                user_text = message.payload.get("text", "")
                context = message.payload.get("context")
                effective_store = message.payload.get("store_id") or store_id
                quick_mode = bool(message.payload.get("quick", False))

                if not user_text.strip():
                    await _send_error(websocket, "EMPTY_TEXT", "Texto vacío")
                    continue
                if not effective_store:
                    await _send_error(
                        websocket, "MISSING_STORE_ID", "store_id no provisto"
                    )
                    continue

                logger.info(f"[{connection_id}] TEXT_COMMAND: {user_text}")
                try:
                    result = await pipeline.process_text(
                        text=user_text,
                        store_id=effective_store,
                        context=context,
                    )

                    # NUEVO: si es BUSINESS_INTEL, enriquecer con analytics
                    analytics_payload = None
                    if result.detected_intent == "BUSINESS_INTEL":
                        try:
                            from app.dependencies import (
                                get_groq as _gg,
                                get_redis as _gr,
                                get_db as _gd,
                            )
                            from app.services.analytics_service import AnalyticsService

                            analytics = AnalyticsService(
                                groq=_gg(), redis=_gr(), db=_gd()
                            )
                            analytics_result = await analytics.answer(
                                question=user_text,
                                store_id=effective_store,
                                quick=quick_mode,
                            )
                            analytics_payload = analytics_result.model_dump()
                        except Exception as e:
                            logger.exception(f"Analytics fallback falló: {e}")

                    await _send_result(websocket, result, analytics_payload)
                except Exception as e:
                    logger.exception(f"Error en pipeline (text): {e}")
                    await _send_error(websocket, "PIPELINE_ERROR", str(e))

            elif message.event == "AUDIO_START":
                audio_buffer.clear()
                audio_in_progress = True
                audio_context = message.payload.get("context")
                logger.debug(f"[{connection_id}] AUDIO_START")

            elif message.event == "AUDIO_END":
                if not audio_in_progress:
                    await _send_error(
                        websocket, "NO_AUDIO_TURN", "No hay turno de audio activo"
                    )
                    continue

                effective_store = (
                    message.payload.get("store_id") or store_id
                )
                if not effective_store:
                    await _send_error(
                        websocket, "MISSING_STORE_ID", "store_id no provisto"
                    )
                    audio_buffer.clear()
                    audio_in_progress = False
                    continue

                audio_bytes = bytes(audio_buffer)
                audio_buffer.clear()
                audio_in_progress = False

                logger.info(
                    f"[{connection_id}] AUDIO_END: {len(audio_bytes)} bytes"
                )
                try:
                    result = await pipeline.process_audio(
                        audio_bytes,
                        store_id=effective_store,
                        context=audio_context,
                    )
                    await _send_result(websocket, result)
                except Exception as e:
                    logger.exception(f"Error en pipeline (audio): {e}")
                    await _send_error(websocket, "PIPELINE_ERROR", str(e))

            elif message.event == "INTERRUPT_SIGNAL":
                audio_buffer.clear()
                audio_in_progress = False
                resp = WSServerMessage(
                    event="COMMAND_RESULT",
                    payload={
                        "processed": True,
                        "result": {"message": "Interrupt acknowledged"},
                    },
                )
                await websocket.send_text(orjson.dumps(resp.model_dump()).decode())

            elif message.event == "PING":
                resp = WSServerMessage(
                    event="PONG",
                    payload={"server_time": datetime.now().isoformat()},
                )
                await websocket.send_text(orjson.dumps(resp.model_dump()).decode())

            else:
                await _send_error(
                    websocket,
                    "UNKNOWN_EVENT",
                    f"Evento no reconocido: {message.event}",
                )

    except WebSocketDisconnect:
        logger.info(f"WS desconectado: {connection_id}")
    except RuntimeError as e:
        # Starlette lanza RuntimeError cuando intentamos recv después de un disconnect.
        # Esto pasa cuando el cliente cierra muy rápido (típico en React StrictMode).
        if "disconnect" in str(e).lower():
            logger.info(f"WS cerrado por cliente: {connection_id}")
        else:
            logger.error(f"Error fatal WS {connection_id}: {e}")
    except Exception as e:
        logger.error(f"Error fatal WS {connection_id}: {e}")


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    err = WSServerMessage(
        event="ERROR",
        payload={"code": code, "message": message},
    )
    await websocket.send_text(orjson.dumps(err.model_dump()).decode())


async def _send_result(
    websocket: WebSocket,
    result,
    analytics: dict | None = None,
) -> None:
    """Envía un VoicePipelineResult como COMMAND_RESULT."""
    payload = result.model_dump()
    if analytics:
        payload["analytics"] = analytics
    resp = WSServerMessage(
        event="COMMAND_RESULT",
        payload={"processed": True, "result": payload},
    )
    await websocket.send_text(orjson.dumps(resp.model_dump()).decode())