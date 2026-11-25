"""Tests unitarios para la gestión integrada de trabajos asíncronos en src/orchestrator.py."""
import asyncio
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest

from src.orchestrator import JobManager, RUTA_LOCK
from src.downloader import enmascarar_url, es_url_remota, _sin_url


@pytest.fixture(autouse=True)
def limpiar_estado_job_manager():
    """Garantiza aislamiento entre tests restableciendo el estado del singleton."""
    jm = JobManager()
    with jm._lock:
        jm._active_job = None
        jm._subscribers.clear()
        jm._job_history.clear()
    if RUTA_LOCK.exists():
        try:
            RUTA_LOCK.unlink(missing_ok=True)
        except Exception:
            pass
    yield
    with jm._lock:
        jm._active_job = None
        jm._subscribers.clear()
        jm._job_history.clear()
    if RUTA_LOCK.exists():
        try:
            RUTA_LOCK.unlink(missing_ok=True)
        except Exception:
            pass


def test_job_manager_singleton():
    """Comprueba que JobManager implementa un singleton coherente."""
    jm1 = JobManager()
    jm2 = JobManager()
    assert jm1 is jm2


def test_obtener_job_activo_vacio():
    """Verifica que sin jobs ni lockfile, devuelve None."""
    jm = JobManager()
    assert jm.obtener_job_activo() is None


def test_obtener_job_activo_detecta_lockfile_externo(tmp_path):
    """Verifica que detecta un bloqueo iniciado externamente (ej. Streamlit)."""
    jm = JobManager()
    RUTA_LOCK.parent.mkdir(parents=True, exist_ok=True)
    RUTA_LOCK.write_text("Sistemas / Tema_01", encoding="utf-8")

    try:
        activo = jm.obtener_job_activo()
        assert activo is not None
        assert activo["es_externo"] is True
        assert activo["materia"] == "Sistemas"
        assert activo["tema"] == "Tema_01"
        assert activo["status"] == "running"
    finally:
        RUTA_LOCK.unlink(missing_ok=True)


def test_cancelar_job_activo():
    """Verifica que cancelar_job marca el estado cancelado y elimina el lockfile."""
    jm = JobManager()
    RUTA_LOCK.parent.mkdir(parents=True, exist_ok=True)
    RUTA_LOCK.write_text("Test / Dummy", encoding="utf-8")

    with jm._lock:
        jm._active_job = {
            "job_id": "job_12345",
            "materia": "Test",
            "tema": "Dummy",
            "status": "running",
            "phase": "transcripcion",
            "progress": 20,
            "message": "En curso",
        }

    exito = jm.cancelar_job("job_12345")
    assert exito is True
    assert jm.obtener_job_activo() is None
    assert not RUTA_LOCK.exists()


def test_suscribir_eventos_emite_estado_inicial():
    """Verifica que suscribir_eventos emite el estado inicial al conectarse."""
    async def _test():
        jm = JobManager()
        with jm._lock:
            jm._job_history["job_finalizado"] = {
                "job_id": "job_finalizado",
                "status": "completed",
                "phase": "completado",
                "progress": 100,
                "message": "Finalizado con éxito",
            }

        gen = jm.suscribir_eventos("job_finalizado")
        primer_evento = await gen.__anext__()
        assert "data: " in primer_evento
        assert "completed" in primer_evento
        assert "job_finalizado" in primer_evento

    asyncio.run(_test())


# ---------------------------------------------------------------------------
# Tests de seguridad y privacidad en URLs (Zero PII y enmascaramiento)
# ---------------------------------------------------------------------------

def test_enmascarar_url_elimina_tokens_y_firmas():
    """Verifica que URLs firmadas con tokens sensibles se reducen a esquema://host/…"""
    url_sensible = (
        "https://cdn.institucion.edu/content/video_123.mp4"
        "?Expires=1799999999&Signature=ABCxyzSecretToken12345&Key-Pair-Id=K12345"
    )
    enmascarada = enmascarar_url(url_sensible)
    assert enmascarada == "https://cdn.institucion.edu/…"
    assert "Signature" not in enmascarada
    assert "Expires" not in enmascarada
    assert "SecretToken" not in enmascarada


def test_enmascarar_url_ignora_rutas_locales():
    """Rutas locales o cadenas no-HTTP se devuelven intactas."""
    ruta_local = "/Users/alumno/clases/Programacion/audio.mp4"
    assert enmascarar_url(ruta_local) == ruta_local
    assert enmascarar_url("") == ""
    assert enmascarar_url(None) == ""


def test_sin_url_elimina_urls_de_mensajes_de_error():
    """Comprueba que un mensaje de error con URLs completas las reemplaza por versiones seguras."""
    url = "https://cdn.example.com/stream/privado.m4a?token=xyz"
    mensaje = f"Error 403 al conectar con {url}: stream no autorizado."
    resultado = _sin_url(mensaje, url)
    assert "https://cdn.example.com/…" in resultado
    assert "token=xyz" not in resultado
    assert "privado.m4a" not in resultado


def test_obtener_job_activo_enmascara_url_remota():
    """Verifica que obtener_job_activo nunca expone la URL remota completa."""
    jm = JobManager()
    url_secreta = "https://servidor.edu/grabacion.mp4?auth_token=super_secreto_123"
    with jm._lock:
        jm._active_job = {
            "job_id": "job_mask_test",
            "materia": "BBDD",
            "tema": "Tema_01",
            "origen": url_secreta,
            "tipo_origen": "url",
            "status": "running",
            "phase": "descarga",
            "progress": 5,
            "message": "Descargando...",
        }

    activo = jm.obtener_job_activo()
    assert activo is not None
    assert activo["origen"] == "https://servidor.edu/…"
    assert "super_secreto" not in activo["origen"]


def test_obtener_job_activo_mantiene_origen_local():
    """Verifica que si el origen es un archivo local, se mantiene como ruta."""
    jm = JobManager()
    with jm._lock:
        jm._active_job = {
            "job_id": "job_local_test",
            "materia": "BBDD",
            "tema": "Tema_01",
            "origen": "/tmp/archivo_local.pptx",
            "tipo_origen": "upload",
            "status": "running",
            "phase": "extraccion",
            "progress": 30,
            "message": "Extrayendo...",
        }

    activo = jm.obtener_job_activo()
    assert activo is not None
    assert activo["origen"] == "/tmp/archivo_local.pptx"

