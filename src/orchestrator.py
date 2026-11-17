"""
Motor de orquestación centralizado para LectureFlow.
Desacoplado de la interfaz de usuario (Streamlit) y reutilizable tanto por CLI
como por workers en segundo plano y la aplicación web.

Fases secuenciales:
  1. Transcripción (Whisper: CUDA en Windows / MLX en macOS Metal) con soporte Checkpoint.
  2. Síntesis pedagógica (Ollama Qwen 2.5) con descarga determinista de VRAM.
  3. Auditoría determinista de apuntes (validación de reglas Markdown y timestamps).
  4. Exportación opcional a Notion (sincronización con base de datos de apuntes).
  5. Notificación por Telegram (éxito o reporte de incidencias).
"""
from __future__ import annotations

import asyncio
import datetime
import html
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Union

from src.checkpoint_manager import (
    CheckpointManager,
    FASE_TRANSCRIBIENDO,
    FASE_SINTETIZANDO,
    FASE_EXPORTANDO,
    FASE_COMPLETADO,
)
from src.generar_apuntes import (
    descargar_modelo_ollama,
    generar_preguntas_clase,
    MODEL as MODELO_OLLAMA,
)
from src.auditor import auditar_apuntes, ResultadoAuditoria
from src.notion_exporter import exportar_a_notion, notion_configurado
from src.notificador import (
    notificar_clase_completada,
    notificar_error,
    enviar_mensaje,
)
from src.cola_manager import ColaManager
from src.downloader import descargar_audio, es_url_remota, enmascarar_url
from src.extractores_documentos import extraer_texto_pptx, extraer_texto_pdf

logger = logging.getLogger("orchestrator")

ROOT_DIR = Path(__file__).resolve().parent.parent
CARPETA_BASE = ROOT_DIR / "clases"
RUTA_LOCK = ROOT_DIR / "data" / ".procesando.lock"
TIMEOUT_SUBPROCESO = 14400  # 4 horas para clases extensas (>2h)

ProgresoCallback = Callable[[str, int, str], None]
LineaCallback = Callable[[str], None]


def normalizar_nombre(texto: str) -> str:
    """Elimina caracteres problemáticos para nombres de carpetas en el sistema de archivos."""
    caracteres_validos = "-_.() abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    limpio = "".join(c for c in texto if c in caracteres_validos)
    return limpio.strip().replace(" ", "_")


def es_ruta_segura(ruta_destino: Union[str, Path], base: Union[str, Path] = CARPETA_BASE) -> bool:
    """Valida que la ruta pertenezca estrictamente al subárbol permitido."""
    base_real = os.path.realpath(str(base))
    candidata_real = os.path.realpath(str(ruta_destino))
    return candidata_real.startswith(base_real + os.sep) or candidata_real == base_real


def obtener_python_venv() -> str:
    """Devuelve la ruta al intérprete Python del entorno virtual del proyecto."""
    if sys.platform == "win32":
        py_win = ROOT_DIR / "venv_win" / "Scripts" / "python.exe"
        if py_win.exists():
            return str(py_win)
    else:
        py_mac = ROOT_DIR / "venv" / "bin" / "python"
        if py_mac.exists():
            return str(py_mac)
    return sys.executable



class PipelineOrchestrator:
    """Orquestador desacoplado del pipeline de procesamiento de clases.

    Parámetros
    ----------
    callback_progreso:
        Función opcional ``(fase: str, progreso: int, mensaje: str) -> None``.
    callback_linea:
        Función opcional ``(linea: str) -> None`` que recibe cada línea de stdout
        emitida en tiempo real por los subprocesos de Whisper u Ollama.
    """

    def __init__(
        self,
        callback_progreso: Optional[ProgresoCallback] = None,
        callback_linea: Optional[LineaCallback] = None,
    ) -> None:
        self.callback_progreso = callback_progreso
        self.callback_linea = callback_linea

    def _emitir_progreso(self, fase: str, porcentaje: int, mensaje: str) -> None:
        if self.callback_progreso:
            try:
                self.callback_progreso(fase, porcentaje, mensaje)
            except Exception as e:
                print(f"[ORCHESTRATOR] Advertencia en callback_progreso: {e}", file=sys.stderr)

    def _emitir_linea(self, linea: str) -> None:
        if self.callback_linea:
            try:
                self.callback_linea(linea)
            except Exception as e:
                print(f"[ORCHESTRATOR] Advertencia en callback_linea: {e}", file=sys.stderr)
        else:
            print(linea, end="", flush=True)

    def _ejecutar_subproceso_stream(self, comando: list[str], timeout: int = TIMEOUT_SUBPROCESO) -> None:
        """Ejecuta un subproceso leyendo stdout en tiempo real y garantizando

        el cierre y terminación forzosa en caso de fallo o interrupción.
        """
        proceso = subprocess.Popen(
            comando,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            universal_newlines=True,
        )
        t_inicio = time.monotonic()
        try:
            while True:
                linea = proceso.stdout.readline() if proceso.stdout else ""
                if not linea and proceso.poll() is not None:
                    break
                if linea:
                    self._emitir_linea(linea)
                if timeout and (time.monotonic() - t_inicio > timeout):
                    proceso.kill()
                    raise TimeoutError(f"Subproceso excedió el tiempo límite de {timeout}s: {' '.join(comando[:3])}")
        except Exception:
            if proceso.poll() is None:
                proceso.kill()
            raise
        finally:
            if proceso.stdout:
                try:
                    proceso.stdout.close()
                except OSError:
                    pass

        codigo = proceso.wait()
        if codigo != 0:
            raise subprocess.CalledProcessError(codigo, comando)

    def procesar_clase(
        self,
        video_path: Union[str, Path],
        materia: str,
        nombre_clase: str,
        modo_reanudacion: bool = False,
        exportar_notion: bool = True,
        solo_apuntes: bool = False,
        forzar_transcripcion: bool = False,
    ) -> Dict[str, Any]:
        """Ejecuta el pipeline completo de una clase de principio a fin.

        Devuelve un diccionario con los resultados y metadatos de la sesión.
        """
        t_inicio_total = time.monotonic()
        materia_clean = normalizar_nombre(materia)
        clase_clean = normalizar_nombre(nombre_clase)
        directorio_destino = CARPETA_BASE / materia_clean / clase_clean

        if not es_ruta_segura(directorio_destino):
            raise ValueError(f"Ruta de destino no segura o fuera del directorio base: {directorio_destino}")

        directorio_destino.mkdir(parents=True, exist_ok=True)
        ruta_transcripcion = directorio_destino / "transcripcion.txt"
        ruta_apuntes = directorio_destino / "apuntes.md"

        video_path_str_raw = str(video_path).strip()

        # ---------------------------------------------------------------
        # FASE 0: Descarga de Audio (solo si video_path es URL remota)
        # ---------------------------------------------------------------
        if es_url_remota(video_path_str_raw) and not solo_apuntes:
            self._emitir_progreso("descarga", 2, "Fase 0/4: Descargando audio desde URL remota…")
            self._emitir_linea(f"[DESCARGA] URL detectada: {enmascarar_url(video_path_str_raw)}\n")
            try:
                ruta_descargada = descargar_audio(
                    url=video_path_str_raw,
                    directorio_destino=directorio_destino,
                    nombre_base="audio_original",
                    callback_progreso=self.callback_progreso,
                )
                vid_path_str = str(ruta_descargada)
                self._emitir_progreso("descarga", 14, f"Audio descargado: {ruta_descargada.name}")
                self._emitir_linea(f"[DESCARGA] Guardado en: {ruta_descargada}\n")
            except RuntimeError as exc_dl:
                raise RuntimeError(f"Descarga fallida: {exc_dl}") from exc_dl
        else:
            vid_path_str = str(Path(video_path_str_raw).resolve()) if video_path_str_raw else ""

        # Mover o copiar el archivo local a la carpeta de la clase si no está allí
        if vid_path_str and os.path.exists(vid_path_str) and not solo_apuntes:
            archivo_en_carpeta = directorio_destino / Path(vid_path_str).name
            if not archivo_en_carpeta.exists():
                self._emitir_linea(f"-> Copiando archivo multimedia a carpeta de destino: {archivo_en_carpeta.name}\n")
                shutil.copy2(vid_path_str, archivo_en_carpeta)
                vid_path_str = str(archivo_en_carpeta)

        cp = CheckpointManager(str(directorio_destino), vid_path_str)

        try:
            # Detección de presentación PowerPoint o documento PDF
            es_presentacion_pptx = bool(vid_path_str and vid_path_str.lower().endswith(".pptx"))
            es_documento_pdf = bool(vid_path_str and vid_path_str.lower().endswith(".pdf"))

            # ---------------------------------------------------------------
            # FASE 1: Transcripción / Extracción de Contenido
            # ---------------------------------------------------------------
            transcripcion_existe = ruta_transcripcion.exists() and ruta_transcripcion.stat().st_size > 0

            if solo_apuntes:
                if not transcripcion_existe:
                    raise FileNotFoundError(f"Modo solo_apuntes solicitado pero no existe: {ruta_transcripcion}")
                self._emitir_progreso("transcripcion", 50, "Paso 1/2 omitido: usando transcripcion.txt existente.")
                self._emitir_linea(f"[INFO] Reutilizando transcripción existente ({ruta_transcripcion.stat().st_size:,} bytes)\n")
            elif es_presentacion_pptx:
                self._emitir_progreso("transcripcion", 15, "Paso 1/4: Extrayendo contenido de presentación PowerPoint (.pptx)...")
                self._emitir_linea(f"[PPTX] Ingesta directa de diapositivas y notas: {Path(vid_path_str).name}\n")
                
                texto_extraido = extraer_texto_pptx(Path(vid_path_str))
                
                # Guardar en transcripcion.txt para que la fase de síntesis lo procese homogéneamente
                with open(ruta_transcripcion, "w", encoding="utf-8") as f_txt:
                    f_txt.write(texto_extraido)
                
                # Guardar también en contenido_base.txt y transcripcion.json para interoperabilidad
                ruta_contenido_base = directorio_destino / "contenido_base.txt"
                with open(ruta_contenido_base, "w", encoding="utf-8") as f_cb:
                    f_cb.write(texto_extraido)
                
                ruta_trans_json = directorio_destino / "transcripcion.json"
                with open(ruta_trans_json, "w", encoding="utf-8") as f_tj:
                    json.dump(
                        {
                            "fuente": Path(vid_path_str).name,
                            "tipo": "pptx",
                            "tamano_caracteres": len(texto_extraido),
                            "contenido": texto_extraido,
                        },
                        f_tj,
                        ensure_ascii=False,
                        indent=2,
                    )
                
                self._emitir_linea(f"[PPTX] Extracción completada ({len(texto_extraido):,} caracteres). Transcripción de audio omitida.\n")
                self._emitir_progreso("transcripcion", 50, "Extracción de PowerPoint completada con éxito.")
            elif es_documento_pdf:
                self._emitir_progreso("transcripcion", 15, "Paso 1/4: Extrayendo contenido de documento PDF (.pdf)...")
                self._emitir_linea(f"[PDF] Ingesta directa de documento PDF: {Path(vid_path_str).name}\n")
                
                texto_extraido = extraer_texto_pdf(Path(vid_path_str))
                if not texto_extraido.strip():
                    raise ValueError("El archivo PDF no contiene texto legible (posible documento escaneado sin OCR)")
                
                # Guardar en transcripcion.txt para que la fase de síntesis lo procese homogéneamente
                with open(ruta_transcripcion, "w", encoding="utf-8") as f_txt:
                    f_txt.write(texto_extraido)
                
                # Guardar también en contenido_base.txt y transcripcion.json para interoperabilidad
                ruta_contenido_base = directorio_destino / "contenido_base.txt"
                with open(ruta_contenido_base, "w", encoding="utf-8") as f_cb:
                    f_cb.write(texto_extraido)
                
                ruta_trans_json = directorio_destino / "transcripcion.json"
                with open(ruta_trans_json, "w", encoding="utf-8") as f_tj:
                    json.dump(
                        {
                            "fuente": Path(vid_path_str).name,
                            "tipo": "pdf",
                            "tamano_caracteres": len(texto_extraido),
                            "contenido": texto_extraido,
                        },
                        f_tj,
                        ensure_ascii=False,
                        indent=2,
                    )
                
                self._emitir_linea(f"[PDF] Extracción completada ({len(texto_extraido):,} caracteres). Transcripción de audio omitida.\n")
                self._emitir_progreso("transcripcion", 50, "Extracción de PDF completada con éxito.")
            elif transcripcion_existe and not forzar_transcripcion and (
                (not modo_reanudacion and not cp.existe_sesion_previa())
                or cp.fase_actual in (FASE_SINTETIZANDO, FASE_EXPORTANDO)
            ):
                self._emitir_progreso("transcripcion", 50, "Paso 1/2 omitido: Transcripción previa detectada.")
                self._emitir_linea(f"[INFO] Se reutiliza 'transcripcion.txt' ({ruta_transcripcion.name})\n")
            else:
                self._emitir_progreso("transcripcion", 15, "Paso 1/4: Extrayendo audio y transcribiendo con Whisper...")
                cmd_trans = [
                    obtener_python_venv(), "-u",
                    str(ROOT_DIR / "src" / "transcribir.py"),
                    vid_path_str,
                    str(ruta_transcripcion),
                ]
                if modo_reanudacion or cp.existe_sesion_previa():
                    cmd_trans.append("--reanudar")
                    self._emitir_progreso("transcripcion", 20, "Reanudando transcripción desde último checkpoint...")
                else:
                    cp.inicializar_nueva_sesion()

                self._ejecutar_subproceso_stream(cmd_trans)
                self._emitir_progreso("transcripcion", 50, "Transcripción completada con éxito.")

            # ---------------------------------------------------------------
            # FASE 2: Síntesis Pedagógica de Apuntes
            # ---------------------------------------------------------------
            self._emitir_progreso("sintesis", 55, "Paso 2/4: Sintetizando apuntes estructurados...")
            cp.avanzar_fase(FASE_SINTETIZANDO)

            cmd_apuntes = [
                obtener_python_venv(), "-u",
                str(ROOT_DIR / "src" / "generar_apuntes.py"),
                str(ruta_transcripcion),
                str(ruta_apuntes),
            ]
            try:
                self._ejecutar_subproceso_stream(cmd_apuntes)
            except Exception:
                # Si falla la síntesis, desalojamos la VRAM por seguridad
                descargar_modelo_ollama(MODELO_OLLAMA)
                raise

            self._emitir_progreso("sintesis", 80, "Síntesis pedagógica completada.")

            # ---------------------------------------------------------------
            # FASE 3: Auditoría Determinista de Calidad
            # ---------------------------------------------------------------
            self._emitir_progreso("auditoria", 82, "Paso 3/4: Auditando coherencia y calidad de apuntes...")
            texto_apuntes = ""
            if ruta_apuntes.exists():
                with open(ruta_apuntes, "r", encoding="utf-8") as f:
                    texto_apuntes = f.read()

            res_auditoria: Optional[ResultadoAuditoria] = None
            if texto_apuntes:
                res_auditoria = auditar_apuntes(texto_apuntes)
                self._emitir_linea("\n" + "="*50 + "\n[AUDITORÍA DETERMINISTA]\n" + "="*50 + "\n")
                self._emitir_linea(f"  Válido: {res_auditoria.es_valido}\n")
                self._emitir_linea(f"  Timestamps detectados: {res_auditoria.timestamps_detectados}\n")
                self._emitir_linea(f"  Cobertura de términos: {res_auditoria.cobertura_terminos:.0%}\n")
                if res_auditoria.errores:
                    self._emitir_linea(f"  Errores críticos: {len(res_auditoria.errores)}\n")
                if res_auditoria.advertencias:
                    self._emitir_linea(f"  Advertencias: {len(res_auditoria.advertencias)}\n")
            self._emitir_progreso("auditoria", 90, "Auditoría completada.")

            # ---------------------------------------------------------------
            # EVALUACIÓN ACTIVA: Generación Desatendida de Preguntas (Quiz)
            # ---------------------------------------------------------------
            if texto_apuntes:
                self._emitir_progreso("quiz", 91, "Paso 3.5/4: Generando banco de preguntas de evaluación activa...")
                ruta_preguntas = directorio_destino / "preguntas.json"
                try:
                    preguntas_quiz = generar_preguntas_clase(
                        texto_apuntes=texto_apuntes,
                        materia=materia_clean,
                        clase=clase_clean,
                    )
                    if preguntas_quiz:
                        with open(ruta_preguntas, "w", encoding="utf-8") as f_quiz:
                            json.dump(preguntas_quiz, f_quiz, indent=2, ensure_ascii=False)
                        msg_quiz = "[QUIZ] Banco de 5 preguntas generado en preguntas.json"
                        self._emitir_linea(f"\n{msg_quiz}\n")
                        logger.info(msg_quiz)
                except Exception as exc_quiz:
                    logger.warning(
                        "Fallo no crítico al generar preguntas para '%s': %s",
                        clase_clean,
                        exc_quiz,
                        exc_info=True,
                    )
                    self._emitir_linea(f"\n[AVISO QUIZ] No se pudieron generar las preguntas: {exc_quiz}\n")
                    descargar_modelo_ollama(MODELO_OLLAMA)
            # ---------------------------------------------------------------
            # FASE 4: Exportación Opcional a Notion
            # ---------------------------------------------------------------
            url_notion: Optional[str] = None
            error_notion: Optional[str] = None

            if exportar_notion and texto_apuntes:
                self._emitir_progreso("exportacion_notion", 92, "Paso 4/4: Sincronizando con base de datos de Notion...")
                cp.avanzar_fase(FASE_EXPORTANDO)
                try:
                    url_notion = exportar_a_notion(clase_clean, materia_clean, texto_apuntes)
                    self._emitir_linea(f"\n[NOTION] Exportado exitosamente: {url_notion}\n")
                    self._emitir_progreso("exportacion_notion", 98, "Sincronizado con Notion.")
                except Exception as exc_notion:
                    error_notion = str(exc_notion)
                    logger.error(
                        "Error al exportar a Notion para la clase '%s': %s",
                        clase_clean, error_notion, exc_info=True
                    )
                    self._emitir_linea(f"\n[NOTION ERROR] Falló la exportación a Notion: {error_notion}\n")
                    self._emitir_progreso("exportacion_notion", 95, f"⚠️ Error en Notion: {error_notion[:60]}")

            # Finalizar sesión de checkpoint
            cp.marcar_completado()

            # ---------------------------------------------------------------
            # FASE 5: Notificación Telegram y Métricas
            # ---------------------------------------------------------------
            duracion_seg = int(time.monotonic() - t_inicio_total)
            duracion_str = f"{duracion_seg // 60}m {duracion_seg % 60}s"

            if error_notion:
                # Si falló Notion: no enviar mensaje triunfal general.
                # Notificar advertencia específica de fallo de Notion por Telegram.
                detalle_limpio = html.escape(error_notion[:300])
                msg_aviso = (
                    f"✅ Clase procesada localmente pero ⚠️ falló la exportación a Notion: {detalle_limpio}"
                )
                enviar_mensaje(msg_aviso)
                self._emitir_progreso(
                    "completado",
                    100,
                    f"Clase '{clase_clean}' procesada localmente (⚠️ falló Notion)."
                )
            else:
                notificar_clase_completada(
                    nombre_clase=clase_clean.replace("_", " "),
                    duracion=duracion_str,
                    url_notion=url_notion,
                )
                self._emitir_progreso("completado", 100, f"¡Clase '{clase_clean}' completada en {duracion_str}!")

            return {
                "exito": True,
                "materia": materia_clean,
                "nombre_clase": clase_clean,
                "directorio": str(directorio_destino),
                "ruta_transcripcion": str(ruta_transcripcion),
                "ruta_apuntes": str(ruta_apuntes),
                "url_notion": url_notion,
                "error_notion": error_notion,
                "duracion": duracion_str,
                "duracion_seg": duracion_seg,
                "auditoria": res_auditoria,
                "error": None,
            }

        except Exception as exc:
            msg_error = str(exc)
            self._emitir_progreso("error", 0, f"Fallo en pipeline: {msg_error}")
            notificar_error(
                contexto=f"Clase: {clase_clean.replace('_', ' ')}",
                detalle=msg_error[:300],
            )
            return {
                "exito": False,
                "materia": materia_clean,
                "nombre_clase": clase_clean,
                "directorio": str(directorio_destino),
                "ruta_transcripcion": str(ruta_transcripcion),
                "ruta_apuntes": str(ruta_apuntes),
                "url_notion": None,
                "error_notion": None,
                "duracion": None,
                "duracion_seg": int(time.monotonic() - t_inicio_total),
                "auditoria": None,
                "error": msg_error,
            }

    def procesar_trabajo_cola(
        self,
        trabajo: dict,
        exportar_notion: Optional[bool] = None,
        cola_manager: Optional[ColaManager] = None,
    ) -> bool:
        """Procesa de forma atómica un trabajo de la cola persistente.

        Actualiza su estado a 'en_progreso' y posteriormente a 'completado' o 'error'.
        """
        if exportar_notion is None:
            exportar_notion = notion_configurado()

        trabajo_id = trabajo.get("id")
        video_path = trabajo.get("video_path", "")
        materia = trabajo.get("materia", "General")
        nombre_clase = trabajo.get("nombre_clase", "Clase")
        directorio_clase = trabajo.get("directorio_clase", "")

        if cola_manager and trabajo_id:
            cola_manager.marcar_en_progreso(trabajo_id)

        # Detectar si ya tenía checkpoint parcial
        modo_reanudar = False
        if directorio_clase and os.path.exists(directorio_clase):
            cp = CheckpointManager(directorio_clase, video_path)
            if cp.existe_sesion_previa():
                modo_reanudar = True

        resultado = self.procesar_clase(
            video_path=video_path,
            materia=materia,
            nombre_clase=nombre_clase,
            modo_reanudacion=modo_reanudar,
            exportar_notion=exportar_notion,
        )

        if resultado["exito"]:
            if cola_manager and trabajo_id:
                cola_manager.marcar_completado(trabajo_id)
            return True
        else:
            if cola_manager and trabajo_id:
                cola_manager.marcar_error(trabajo_id, str(resultado["error"])[:200])
            return False

    def regenerar_apuntes_clase(
        self,
        materia: str,
        clase: str,
    ) -> Dict[str, Any]:
        """Regenera los apuntes Markdown y el banco de preguntas a partir de la transcripción existente."""
        materia_clean = normalizar_nombre(materia)
        clase_clean = normalizar_nombre(clase)
        directorio_clase = CARPETA_BASE / materia_clean / clase_clean

        if not es_ruta_segura(directorio_clase):
            raise ValueError(f"Ruta no permitida: {directorio_clase}")

        ruta_transcripcion = directorio_clase / "transcripcion.txt"
        if not ruta_transcripcion.exists():
            raise ValueError(f"No existe transcripcion.txt para esta clase ({materia}/{clase})")

        ruta_apuntes = directorio_clase / "apuntes.md"
        ruta_preguntas = directorio_clase / "preguntas.json"

        t_inicio = time.monotonic()
        self._emitir_progreso("inicio", 5, f"Iniciando regeneración para '{clase_clean}'...")

        # 1. Síntesis pedagógica directa con generar_apuntes.py
        self._emitir_progreso("sintesis", 15, "Sintetizando apuntes con los nuevos prompts pedagógicos...")
        cmd_apuntes = [
            obtener_python_venv(), "-u",
            str(ROOT_DIR / "src" / "generar_apuntes.py"),
            str(ruta_transcripcion),
            str(ruta_apuntes),
        ]
        try:
            self._ejecutar_subproceso_stream(cmd_apuntes)
        except Exception:
            descargar_modelo_ollama(MODELO_OLLAMA)
            raise

        self._emitir_progreso("sintesis", 80, "Síntesis pedagógica completada.")

        # 2. Generar banco de preguntas para Active Recall (SM-2)
        texto_apuntes = ""
        if ruta_apuntes.exists():
            with open(ruta_apuntes, "r", encoding="utf-8") as f:
                texto_apuntes = f.read()

        preguntas_quiz: list[dict] = []
        if texto_apuntes:
            self._emitir_progreso("quiz", 85, "Regenerando banco de preguntas de evaluación activa...")
            try:
                preguntas_quiz = generar_preguntas_clase(
                    texto_apuntes=texto_apuntes,
                    materia=materia_clean,
                    clase=clase_clean,
                )
                if preguntas_quiz:
                    with open(ruta_preguntas, "w", encoding="utf-8") as f_quiz:
                        json.dump(preguntas_quiz, f_quiz, indent=2, ensure_ascii=False)
                    self._emitir_linea("\n[QUIZ] Banco de preguntas regenerado con éxito.\n")
            except Exception as exc_quiz:
                logger.warning("Fallo no crítico al regenerar preguntas para '%s': %s", clase_clean, exc_quiz)
                self._emitir_linea(f"\n[AVISO QUIZ] No se pudieron generar las preguntas: {exc_quiz}\n")
                descargar_modelo_ollama(MODELO_OLLAMA)

        duracion_seg = int(time.monotonic() - t_inicio)
        duracion_str = f"{duracion_seg // 60}m {duracion_seg % 60}s"

        self._emitir_progreso("completado", 100, f"Apuntes y preguntas regenerados con éxito en {duracion_str}.")

        return {
            "exito": True,
            "materia": materia_clean,
            "clase": clase_clean,
            "duracion": duracion_str,
            "apuntes_generados": ruta_apuntes.exists(),
            "preguntas_generadas": len(preguntas_quiz),
        }


def regenerar_apuntes_clase(
    materia: str,
    clase: str,
    callback_progreso: Optional[ProgresoCallback] = None,
    callback_linea: Optional[LineaCallback] = None,
) -> Dict[str, Any]:
    """Función de conveniencia para regenerar apuntes invocando a PipelineOrchestrator."""
    orch = PipelineOrchestrator(
        callback_progreso=callback_progreso,
        callback_linea=callback_linea,
    )
    return orch.regenerar_apuntes_clase(materia, clase)


# ==============================================================================
# GESTIÓN ASÍNCRONA DE TRABAJOS Y SSE (JobManager Integrado)
# ==============================================================================

class JobManager:
    """Gestor singleton integrado en el orquestador para ejecuciones asíncronas con SSE."""

    _instance: Optional[JobManager] = None

    def __new__(cls) -> JobManager:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init_manager()
        return cls._instance

    def _init_manager(self) -> None:
        self._lock = threading.Lock()
        self._active_job: Optional[Dict[str, Any]] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._subscribers: Dict[str, Set[asyncio.Queue]] = {}
        self._job_history: Dict[str, Dict[str, Any]] = {}

    def obtener_job_activo(self) -> Optional[Dict[str, Any]]:
        """Devuelve el estado del job en curso o detecta si existe un lockfile externo."""
        with self._lock:
            if self._active_job and self._active_job.get("status") == "running":
                res = {
                    k: v for k, v in self._active_job.items()
                    if k not in ("subscribers",)
                }
                if res.get("origen"):
                    res["origen"] = enmascarar_url(res["origen"])
                return res

        if RUTA_LOCK.exists():
            try:
                contenido = RUTA_LOCK.read_text(encoding="utf-8").strip() or "Proceso en curso"
            except Exception:
                contenido = "Proceso en curso"

            partes = contenido.split(" / ")
            materia = partes[0].strip() if len(partes) > 0 else "General"
            tema = partes[1].strip() if len(partes) > 1 else contenido

            return {
                "job_id": "external",
                "materia": materia,
                "tema": tema,
                "status": "running",
                "phase": "procesando_externo",
                "progress": 50,
                "message": f"Procesamiento en curso en interfaz Streamlit ({contenido})",
                "created_at": datetime.datetime.now().isoformat(),
                "es_externo": True,
            }

        return None

    def _broadcast(self, job_id: str, evento: Dict[str, Any]) -> None:
        """Emite un evento a todos los suscriptores conectados al SSE."""
        colas = list(self._subscribers.get(job_id, set()))
        for q in colas:
            try:
                q.put_nowait(evento)
            except Exception as e:
                logger.debug("Fallo al entregar evento a suscriptor: %s", e)

    def iniciar_job(
        self,
        materia: str,
        tema: str,
        origen: str,
        tipo_origen: str,
        opciones: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Inicia una tarea de procesamiento en un hilo secundario y emite telemetría."""
        with self._lock:
            if self._active_job and self._active_job.get("status") == "running":
                raise RuntimeError(
                    f"Ya existe una tarea activa: {self._active_job.get('materia')} / {self._active_job.get('tema')}"
                )

            if RUTA_LOCK.exists():
                raise RuntimeError("El archivo de bloqueo data/.procesando.lock ya está activo.")

            job_id = uuid.uuid4().hex[:10]
            opciones_limpias = opciones or {}

            RUTA_LOCK.parent.mkdir(parents=True, exist_ok=True)
            RUTA_LOCK.write_text(f"{materia} / {tema}", encoding="utf-8")

            job_data: Dict[str, Any] = {
                "job_id": job_id,
                "materia": materia,
                "tema": tema,
                "origen": origen,
                "tipo_origen": tipo_origen,
                "status": "running",
                "phase": "iniciando",
                "progress": 1,
                "message": "Inicializando pipeline de procesamiento...",
                "created_at": datetime.datetime.now().isoformat(),
                "completed_at": None,
                "error": None,
            }

            self._active_job = job_data
            self._subscribers[job_id] = set()

            self._worker_thread = threading.Thread(
                target=self._ejecutar_pipeline_hilo,
                args=(job_id, materia, tema, origen, opciones_limpias),
                daemon=True,
                name=f"Worker-{job_id}",
            )
            self._worker_thread.start()

            return {
                "job_id": job_id,
                "status": "running",
                "materia": materia,
                "tema": tema,
                "message": "Procesamiento iniciado con éxito.",
            }

    def _ejecutar_pipeline_hilo(
        self,
        job_id: str,
        materia: str,
        tema: str,
        origen: str,
        opciones: Dict[str, Any],
    ) -> None:
        """Ejecuta el PipelineOrchestrator en segundo plano y actualiza el estado."""
        def callback_progreso(fase: str, progreso: int, mensaje: str) -> None:
            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["phase"] = fase
                    self._active_job["progress"] = progreso
                    self._active_job["message"] = mensaje

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "running",
                "phase": fase,
                "progress": progreso,
                "message": mensaje,
            })

        try:
            callback_progreso("inicio", 3, f"Preparando ingesta para '{tema}'...")

            orquestador = PipelineOrchestrator(
                callback_progreso=callback_progreso,
                callback_linea=None,
            )

            resultado = orquestador.procesar_clase(
                video_path=origen,
                materia=materia,
                nombre_clase=tema,
                modo_reanudacion=opciones.get("modo_reanudacion", False),
                exportar_notion=opciones.get("exportar_notion", True),
                solo_apuntes=opciones.get("solo_apuntes", False),
                forzar_transcripcion=opciones.get("forzar_transcripcion", False),
            )

            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["status"] = "completed"
                    self._active_job["phase"] = "completado"
                    self._active_job["progress"] = 100
                    self._active_job["message"] = "Clase procesada y sintetizada con éxito."
                    self._active_job["completed_at"] = datetime.datetime.now().isoformat()
                    self._active_job["resultado"] = resultado
                    self._job_history[job_id] = dict(self._active_job)

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "completed",
                "phase": "completado",
                "progress": 100,
                "message": "Clase procesada y sintetizada con éxito.",
            })

        except Exception as exc:
            logger.error("Fallo durante el procesamiento del job %s: %s", job_id, exc, exc_info=True)
            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["status"] = "failed"
                    self._active_job["phase"] = "error"
                    self._active_job["error"] = str(exc)
                    self._active_job["message"] = f"Error en procesamiento: {exc}"
                    self._active_job["completed_at"] = datetime.datetime.now().isoformat()
                    self._job_history[job_id] = dict(self._active_job)

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "failed",
                "phase": "error",
                "progress": self._active_job.get("progress", 0) if self._active_job else 0,
                "message": f"Error: {exc}",
                "error": str(exc),
            })

        finally:
            try:
                RUTA_LOCK.unlink(missing_ok=True)
            except Exception as e:
                logger.warning("Fallo al eliminar lockfile tras finalizar job: %s", e)

            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job = None

    async def suscribir_eventos(self, job_id: str) -> AsyncGenerator[str, None]:
        """Generador asíncrono para Server-Sent Events (SSE)."""
        queue: asyncio.Queue = asyncio.Queue()

        with self._lock:
            if job_id not in self._subscribers:
                self._subscribers[job_id] = set()
            self._subscribers[job_id].add(queue)

            estado_actual = None
            if self._active_job and self._active_job.get("job_id") == job_id:
                estado_actual = {
                    "job_id": job_id,
                    "status": self._active_job.get("status"),
                    "phase": self._active_job.get("phase"),
                    "progress": self._active_job.get("progress"),
                    "message": self._active_job.get("message"),
                }
            elif job_id in self._job_history:
                hist = self._job_history[job_id]
                estado_actual = {
                    "job_id": job_id,
                    "status": hist.get("status"),
                    "phase": hist.get("phase"),
                    "progress": hist.get("progress"),
                    "message": hist.get("message"),
                }

        if estado_actual:
            yield f"data: {json.dumps(estado_actual, ensure_ascii=False)}\n\n"
            if estado_actual.get("status") in ("completed", "failed", "cancelled"):
                return

        try:
            while True:
                try:
                    evento = await asyncio.wait_for(queue.get(), timeout=12.0)
                    yield f"data: {json.dumps(evento, ensure_ascii=False)}\n\n"

                    if evento.get("status") in ("completed", "failed", "cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            with self._lock:
                if job_id in self._subscribers and queue in self._subscribers[job_id]:
                    self._subscribers[job_id].remove(queue)
                    if not self._subscribers[job_id] and (not self._active_job or self._active_job.get("job_id") != job_id):
                        del self._subscribers[job_id]

    def cancelar_job(self, job_id: str) -> bool:
        """Cancela el job activo si coincide con el job_id y libera el lockfile."""
        with self._lock:
            if self._active_job and self._active_job.get("job_id") == job_id:
                self._active_job["status"] = "cancelled"
                self._active_job["phase"] = "cancelado"
                self._active_job["message"] = "Procesamiento cancelado por el usuario."
                self._active_job["completed_at"] = datetime.datetime.now().isoformat()
                self._job_history[job_id] = dict(self._active_job)
                self._active_job = None

                try:
                    RUTA_LOCK.unlink(missing_ok=True)
                except Exception:
                    pass

                self._broadcast(job_id, {
                    "job_id": job_id,
                    "status": "cancelled",
                    "phase": "cancelado",
                    "progress": 0,
                    "message": "Procesamiento cancelado por el usuario.",
                })
                return True

        if RUTA_LOCK.exists():
            try:
                RUTA_LOCK.unlink(missing_ok=True)
                return True
            except Exception:
                pass

        return False

    def iniciar_regeneracion(
        self,
        materia: str,
        clase: str,
    ) -> Dict[str, Any]:
        """Inicia la regeneración de apuntes a partir de transcripcion.txt en un hilo secundario con SSE."""
        with self._lock:
            if self._active_job and self._active_job.get("status") == "running":
                raise RuntimeError(
                    f"Ya existe una tarea activa: {self._active_job.get('materia')} / {self._active_job.get('tema')}"
                )

            if RUTA_LOCK.exists():
                raise RuntimeError("El archivo de bloqueo data/.procesando.lock ya está activo.")

            directorio = CARPETA_BASE / normalizar_nombre(materia) / normalizar_nombre(clase)
            if not es_ruta_segura(directorio):
                raise ValueError(f"Ruta no permitida: {directorio}")

            ruta_trans = directorio / "transcripcion.txt"
            if not ruta_trans.exists():
                raise ValueError("No existe transcripcion.txt para esta clase")

            job_id = uuid.uuid4().hex[:10]

            RUTA_LOCK.parent.mkdir(parents=True, exist_ok=True)
            RUTA_LOCK.write_text(f"{materia} / {clase} (Regeneración)", encoding="utf-8")

            job_data: Dict[str, Any] = {
                "job_id": job_id,
                "materia": materia,
                "tema": clase,
                "tipo_origen": "regeneracion",
                "status": "running",
                "phase": "iniciando",
                "progress": 5,
                "message": f"Iniciando regeneración de apuntes para '{clase}'...",
                "created_at": datetime.datetime.now().isoformat(),
                "completed_at": None,
                "error": None,
            }

            self._active_job = job_data
            self._subscribers[job_id] = set()

            self._worker_thread = threading.Thread(
                target=self._ejecutar_regeneracion_hilo,
                args=(job_id, materia, clase),
                daemon=True,
                name=f"RegenWorker-{job_id}",
            )
            self._worker_thread.start()

            return {
                "job_id": job_id,
                "status": "started",
                "materia": materia,
                "clase": clase,
                "message": "Regeneración iniciada con éxito.",
            }

    def _ejecutar_regeneracion_hilo(
        self,
        job_id: str,
        materia: str,
        clase: str,
    ) -> None:
        """Ejecuta la regeneración de apuntes en segundo plano emitiendo eventos SSE."""
        def callback_progreso(fase: str, progreso: int, mensaje: str) -> None:
            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["phase"] = fase
                    self._active_job["progress"] = progreso
                    self._active_job["message"] = mensaje

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "running",
                "phase": fase,
                "progress": progreso,
                "message": mensaje,
            })

        try:
            resultado = regenerar_apuntes_clase(
                materia=materia,
                clase=clase,
                callback_progreso=callback_progreso,
            )

            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["status"] = "completed"
                    self._active_job["phase"] = "completado"
                    self._active_job["progress"] = 100
                    self._active_job["message"] = "Apuntes y preguntas regenerados con éxito."
                    self._active_job["completed_at"] = datetime.datetime.now().isoformat()
                    self._active_job["resultado"] = resultado
                    self._job_history[job_id] = dict(self._active_job)

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "completed",
                "phase": "completado",
                "progress": 100,
                "message": "Apuntes y preguntas regenerados con éxito.",
            })

        except Exception as exc:
            logger.error("Fallo durante la regeneración del job %s: %s", job_id, exc, exc_info=True)
            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job["status"] = "failed"
                    self._active_job["phase"] = "error"
                    self._active_job["error"] = str(exc)
                    self._active_job["message"] = f"Error en regeneración: {exc}"
                    self._active_job["completed_at"] = datetime.datetime.now().isoformat()
                    self._job_history[job_id] = dict(self._active_job)

            self._broadcast(job_id, {
                "job_id": job_id,
                "status": "failed",
                "phase": "error",
                "progress": self._active_job.get("progress", 0) if self._active_job else 0,
                "message": f"Error: {exc}",
                "error": str(exc),
            })

        finally:
            try:
                RUTA_LOCK.unlink(missing_ok=True)
            except Exception as e:
                logger.warning("Fallo al eliminar lockfile tras finalizar regeneración: %s", e)

            with self._lock:
                if self._active_job and self._active_job.get("job_id") == job_id:
                    self._active_job = None


# Instancia singleton accesible globalmente
job_manager = JobManager()

# ---------------------------------------------------------------------------
# Gestión del almacén en disco (Disk Store Seam)
# Reexportado para cumplir la regla: views/ solo importa el orquestador
# ---------------------------------------------------------------------------
from src.services.class_service import (
    obtener_arbol_clases,
    renombrar_materia,
    eliminar_materia,
    renombrar_clase,
    mover_clase,
    eliminar_clase,
    leer_apuntes_clase,
    guardar_apuntes_clase,
)


