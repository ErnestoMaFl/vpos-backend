"""
VPOS API — WebSocket de Voz
==============================
Endpoint WebSocket principal para comunicación bidireccional voz↔backend.

Protocolo:
  C2S (Client → Server):
    - TEXT_COMMAND: Comando de texto (testing/fallback táctil)
    - AUDIO_STREAM: Blob binario de audio
    - INTERRUPT_SIGNAL: Cancelar TTS/procesamiento activo

  S2C (Server → Client):
    - PARTIAL_TRANSCRIPT: Transcripción parcial en tiempo real
    - CONTEXT_REFRESH: Actualización del carrito/estado visual
    - COMMAND_RESULT: Resultado final de un comando procesado
    - ERROR: Error con código y mensaje

Fase 0: Solo echo de TEXT_COMMAND para validar la tubería.
"""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from app.models.schemas import WSClientMessage, WSServerMessage
import orjson
import logging
from datetime import datetime

router = APIRouter()
logger = logging.getLogger("vpos.ws")

# Registro de conexiones activas (en producción usar Redis pub/sub)
_active_connections: dict[str, WebSocket] = {}


@router.websocket("/ws/voice")
async def voice_websocket(websocket: WebSocket) -> None:
    """
    WebSocket principal de VPOS.
    Cada sesión de usuario mantiene una conexión persistente.
    """
    await websocket.accept()

    # Generamos un ID temporal (en producción vendrá del JWT)
    connection_id = f"conn_{id(websocket)}"
    _active_connections[connection_id] = websocket
    logger.info(f"WebSocket conectado: {connection_id}")

    try:
        # Enviamos mensaje de bienvenida
        welcome = WSServerMessage(
            event="CONNECTED",
            payload={
                "connection_id": connection_id,
                "message": "VPOS WebSocket activo",
                "protocol_version": "0.1.0",
            },
        )
        await websocket.send_text(orjson.dumps(welcome.model_dump()).decode())

        # Loop principal de mensajes
        while True:
            raw = await websocket.receive_text()

            try:
                data = orjson.loads(raw)
                message = WSClientMessage(**data)
            except Exception as e:
                error_response = WSServerMessage(
                    event="ERROR",
                    payload={
                        "code": "INVALID_MESSAGE",
                        "message": f"Formato de mensaje inválido: {e}",
                    },
                )
                await websocket.send_text(
                    orjson.dumps(error_response.model_dump()).decode()
                )
                continue

            # =============================================
            # Router de eventos C2S
            # =============================================

            if message.event == "TEXT_COMMAND":
                # FASE 0: Echo del comando.
                # FASE 2+: Se enviará al voice_pipeline.
                text = message.payload.get("text", "")
                logger.info(f"[{connection_id}] TEXT_COMMAND: {text}")

                response = WSServerMessage(
                    event="COMMAND_RESULT",
                    payload={
                        "original_text": text,
                        "processed": True,
                        "result": {
                            "message": f"Echo: {text}",
                            "intent": "ECHO",
                        },
                    },
                )
                await websocket.send_text(
                    orjson.dumps(response.model_dump()).decode()
                )

            elif message.event == "AUDIO_STREAM":
                # FASE 2: Se procesará con Groq Whisper.
                # Por ahora respondemos que no está implementado.
                response = WSServerMessage(
                    event="COMMAND_RESULT",
                    payload={
                        "processed": False,
                        "result": {
                            "message": "Audio processing not implemented yet (Phase 2)",
                        },
                    },
                )
                await websocket.send_text(
                    orjson.dumps(response.model_dump()).decode()
                )

            elif message.event == "INTERRUPT_SIGNAL":
                logger.info(f"[{connection_id}] INTERRUPT recibido")
                response = WSServerMessage(
                    event="COMMAND_RESULT",
                    payload={
                        "processed": True,
                        "result": {"message": "Interrupt acknowledged"},
                    },
                )
                await websocket.send_text(
                    orjson.dumps(response.model_dump()).decode()
                )

            elif message.event == "PING":
                # Keep-alive
                response = WSServerMessage(
                    event="PONG",
                    payload={"server_time": datetime.now().isoformat()},
                )
                await websocket.send_text(
                    orjson.dumps(response.model_dump()).decode()
                )

            else:
                response = WSServerMessage(
                    event="ERROR",
                    payload={
                        "code": "UNKNOWN_EVENT",
                        "message": f"Evento no reconocido: {message.event}",
                    },
                )
                await websocket.send_text(
                    orjson.dumps(response.model_dump()).decode()
                )

    except WebSocketDisconnect:
        logger.info(f"WebSocket desconectado: {connection_id}")
    except Exception as e:
        logger.error(f"Error en WebSocket {connection_id}: {e}")
    finally:
        _active_connections.pop(connection_id, None)
