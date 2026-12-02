"""Hilo del sensor RFID (MFRC522 por I2C). Siempre en marcha.

- Cada id leído se guarda como "último id recibido" (se consulta con `SensorPrendas.ultimo_id()`).
- Si lleva más de ESPERA sin verse, se mira en la BD y, si está, se alterna su estado (`in_use`).
- Si NO está en la BD, se avisa por `cola_eventos` con ("DESCONOCIDA", tag_id) para que la app pida la foto.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from queue import Queue
from threading import Event, Thread
from typing import Optional

from database.db import ArmarioDB

log = logging.getLogger(__name__)

ESPERA = timedelta(seconds=5)       # mínimo entre dos cambios de estado (o avisos) de la misma etiqueta


# -----------------------------------------------------------------------------
# 1. FUNCIONES TRABAJADORAS
# -----------------------------------------------------------------------------

def leer_id(lector) -> Optional[str]:
    """UID de la tarjeta que hay en el lector ('AABBCCDD') o None si no hay ninguna."""
    estado, *_ = lector.scan()
    if estado != lector.MIFARE_OK:
        return None
    estado, uid, *_ = lector.identify()
    if estado != lector.MIFARE_OK:
        return None
    return "".join(f"{byte:02X}" for byte in uid[:4])


def olvidar_antiguos(vistos: dict[str, datetime], ahora: datetime) -> None:
    """Quita del diccionario las etiquetas vistas hace más de ESPERA."""
    for tag_id in [t for t, hora in vistos.items() if ahora - hora > ESPERA]:
        del vistos[tag_id]


def cambiar_estado(db: ArmarioDB, tag_id: str) -> bool:
    """Si el id está en la BD, cambia su estado y devuelve True. Si no está, devuelve False."""
    print(f"Detectada prenda con id: {tag_id}")
    nuevo = db.alternar_estado_uso(tag_id)          # None si la prenda no existe
    if nuevo is not None:
        log.info("Prenda %s -> in_use=%s", tag_id, nuevo)
    return nuevo is not None


def trabajador(terminar: Event, ultimo: dict, cola_eventos: Queue, lector=None) -> None:
    if lector is None:                              # import diferido: el proyecto arranca también fuera de la Raspberry
        from mfrc522_i2c import MFRC522
        lector = MFRC522(1, 0x28)
    db = ArmarioDB()
    vistos: dict[str, datetime] = {}                # tag_id -> hora (h:m:s.ms) de la última vez que se vio

    while not terminar.wait(0.1):
        tag_id = leer_id(lector)
        if tag_id is None:
            continue

        ahora = datetime.now()
        ultimo["id"] = tag_id                       # último id recibido (esté o no en la BD)
        olvidar_antiguos(vistos, ahora)             # primero se limpia el diccionario...
        if tag_id not in vistos:                    # ...y solo se actúa con quien no está en él
            if not cambiar_estado(db, tag_id):
                print(f"El id: {tag_id} es nuevo, pidiendo imagen")
                cola_eventos.put(("DESCONOCIDA", tag_id))   # la app debe pedir la foto
        vistos[tag_id] = ahora                      # se renueva: cuenta desde la última vez que se pasó


# -----------------------------------------------------------------------------
# 2. GESTOR DEL HILO
# -----------------------------------------------------------------------------

class SensorPrendas:
    def __init__(self) -> None:
        self.cola_eventos: Queue = Queue()          # ("DESCONOCIDA", tag_id): etiquetas que no están en la BD
        self._terminar = Event()
        self._ultimo: dict = {"id": None}
        self._hilo = Thread(target=trabajador, args=(self._terminar, self._ultimo, self.cola_eventos),
                            name="sensor-rfid", daemon=True)

    def iniciar(self) -> None:
        self._hilo.start()

    def ultimo_id(self) -> Optional[str]:
        """Último id leído por el sensor (None si aún no se ha leído ninguno)."""
        return self._ultimo["id"]

    def cerrar(self) -> None:
        self._terminar.set()
        self._hilo.join(timeout=5)