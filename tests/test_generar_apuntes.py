"""Tests de caracterización de src/generar_apuntes.py.

Texto 100 % sintético. Ollama se sustituye a través del seam `_chat` (única
llamada a ollama.chat del módulo) y `descargar_modelo_ollama`: sin red ni GPU.
"""
import inspect
import json
from pathlib import Path

import pytest

import src.generar_apuntes as ga


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _respuesta(contenido: str, done_reason: str = "stop") -> dict:
    return {"message": {"content": contenido}, "done_reason": done_reason}


def _glosario_base():
    return ga._normalizar_glosario(ga.GLOSARIO_BASE)


TRANSCRIPCION_SINTETICA = "\n".join([
    "[00:00:10] Una variable almacena un valor en memoria durante la ejecucion del programa.",
    "[00:00:20] Para declarar una variable en Java se indica primero el tipo y despues el nombre.",
    "[00:00:30] El tipo int guarda numeros enteros y el tipo double guarda numeros decimales.",
    "[00:00:40] Si usamos una variable sin inicializar el compilador muestra un error.",
])

EXTRACCION_VALIDA = {
    "ideas_clave": [],
    "conceptos": [{
        "termino": "variable",
        "definicion": "almacena un valor en memoria durante la ejecucion del programa",
        "ejemplo": "",
        "evidencia": "00:00:10",
    }],
    "procedimientos": [],
    "errores": [],
    "comparativas": [],
    "ejercicios": [],
    "dudas": [],
}


@pytest.fixture
def llm_falso(monkeypatch):
    """Sustituye el seam LLM. Devuelve el registro de llamadas y descargas."""
    registro = {"chat": [], "descargas": 0, "respuestas": []}

    def fake_chat(prompt_usuario, options, keep_alive, system, schema=None):
        registro["chat"].append({"schema": schema, "keep_alive": keep_alive})
        if registro["respuestas"]:
            return registro["respuestas"].pop(0)
        return _respuesta(json.dumps(EXTRACCION_VALIDA))

    def fake_descargar(modelo=ga.MODEL):
        registro["descargas"] += 1
        return True

    monkeypatch.setattr(ga, "_chat", fake_chat, raising=False)
    monkeypatch.setattr(ga, "descargar_modelo_ollama", fake_descargar)
    monkeypatch.setattr(ga, "cargar_glosario", lambda ruta=None: _glosario_base())
    return registro


# ---------------------------------------------------------------------------
# Seam: una sola puerta de entrada a Ollama
# ---------------------------------------------------------------------------
def test_ollama_chat_solo_se_invoca_desde_el_seam():
    fuente = inspect.getsource(ga)
    assert fuente.count("ollama.chat(") == 1
    assert "ollama.chat(" in inspect.getsource(ga._chat)


# ---------------------------------------------------------------------------
# Preparación de la fuente (funciones puras)
# ---------------------------------------------------------------------------
def test_filtrar_alucinaciones_quita_cierres_repeticiones_y_vacios():
    texto = "\n".join([
        "[00:00:01] Empezamos con el tema de bucles.",
        "[00:00:02] Subtitulos realizados por la comunidad de Amara.org",
        "[00:00:03] vale",
        "[00:00:04] vale",
        "[00:00:05] vale",
        "[00:00:06] vale",
        "[00:00:07] vale",
        "[00:00:08]   ",
    ])
    limpio, eliminadas = ga.filtrar_alucinaciones(texto)
    assert "Amara" not in limpio
    assert limpio.count("vale") == 3
    assert eliminadas == 4  # cierre + 2 repeticiones + 1 vacía


def _clase_con_despedida() -> str:
    lineas = [f"[00:{s // 60:02d}:{s % 60:02d}] Explicacion del bucle for numero {s}." for s in range(0, 160, 10)]
    lineas += [
        "[00:02:40] Bueno, os dejo aqui por hoy.",
        "[00:02:50] Hasta el jueves, nos vemos.",
        "[00:03:00] oye tienes el cargador del portatil",
        "[00:03:10] no, lo tengo en casa",
    ]
    return "\n".join(lineas)


def test_cortar_por_despedida_descarta_charla_posterior():
    recortado, ts = ga.cortar_por_despedida(_clase_con_despedida())
    assert ts == "00:02:50"
    assert "cargador" not in recortado
    assert "nos vemos" in recortado


def test_cortar_por_despedida_sin_despedida_no_toca_el_texto():
    texto = "\n".join(f"[00:00:{s:02d}] Contenido tecnico {s}." for s in range(0, 60, 5))
    recortado, ts = ga.cortar_por_despedida(texto)
    assert ts is None
    assert recortado == texto


def test_aplicar_glosario_corrige_terminos_mal_transcritos():
    texto, n = ga.aplicar_glosario("Abrimos Apache Nervians y hacemos un diagrama WML.", _glosario_base())
    assert texto == "Abrimos Apache NetBeans y hacemos un diagrama UML."
    assert n == 2


def test_dividir_transcripcion_respeta_limite_sin_perder_lineas():
    texto = "\n".join(f"linea {i} " + "x" * 50 for i in range(100))
    bloques = ga.dividir_transcripcion(texto, max_chars=500)
    assert all(len(b) <= 500 for b in bloques)
    assert "\n".join(bloques) == texto


def test_validar_extraccion_rechaza_json_que_no_es_objeto():
    with pytest.raises(ValueError):
        ga.validar_extraccion(["no", "es", "objeto"], TRANSCRIPCION_SINTETICA)


def test_validar_extraccion_descarta_evidencia_fuera_del_fragmento():
    datos = json.loads(json.dumps(EXTRACCION_VALIDA))
    datos["conceptos"][0]["evidencia"] = "01:30:00"
    hechos, descartes = ga.validar_extraccion(datos, TRANSCRIPCION_SINTETICA)
    assert hechos["conceptos"] == []
    assert descartes == 1


# ---------------------------------------------------------------------------
# Pipeline completo con LLM simulado
# ---------------------------------------------------------------------------
def _preparar_clase(tmp_path: Path, texto: str) -> tuple:
    carpeta = tmp_path / "clases" / "Programacion" / "Clase_1"
    carpeta.mkdir(parents=True)
    entrada = carpeta / "transcripcion.txt"
    entrada.write_text(texto, encoding="utf-8")
    return entrada, carpeta / "apuntes.md"


def test_transcripcion_vacia_no_llama_al_modelo_ni_escribe(tmp_path, llm_falso):
    entrada, salida = _preparar_clase(tmp_path, "   \n")
    ga.generar_material_estudio(str(entrada), str(salida))
    assert not salida.exists()
    assert llm_falso["chat"] == []


def test_todos_los_bloques_fallan_no_sobrescribe_y_libera_vram(tmp_path, llm_falso):
    entrada, salida = _preparar_clase(tmp_path, TRANSCRIPCION_SINTETICA)
    salida.write_text("APUNTES PREVIOS", encoding="utf-8")
    llm_falso["respuestas"] = [_respuesta("esto no es json")] * 10

    with pytest.raises(RuntimeError, match="no se sobrescriben"):
        ga.generar_material_estudio(str(entrada), str(salida))

    assert salida.read_text(encoding="utf-8") == "APUNTES PREVIOS"
    assert llm_falso["descargas"] == 1
    assert len(llm_falso["chat"]) == 2  # un bloque x dos intentos


def test_camino_feliz_escribe_artefactos_backup_y_libera_vram(tmp_path, llm_falso):
    entrada, salida = _preparar_clase(tmp_path, TRANSCRIPCION_SINTETICA)
    salida.write_text("APUNTES PREVIOS", encoding="utf-8")

    ga.generar_material_estudio(str(entrada), str(salida))

    contenido = salida.read_text(encoding="utf-8")
    assert "variable" in contenido.lower()
    carpeta = salida.parent
    assert list(carpeta.glob("apuntes.md.bak-*")), "debe crear backup antes de sobrescribir"
    assert (carpeta / "apuntes_evidencias.md").exists()
    hechos = json.loads((carpeta / "apuntes_hechos.json").read_text(encoding="utf-8"))
    assert hechos["conceptos"][0]["termino"] == "variable"
    meta = json.loads((carpeta / "meta.json").read_text(encoding="utf-8"))
    assert meta["revisada"] is False
    assert llm_falso["descargas"] == 1
    assert all(c["schema"] is ga.SCHEMA_EXTRACCION for c in llm_falso["chat"])


# ---------------------------------------------------------------------------
# Banco de preguntas
# ---------------------------------------------------------------------------
PREGUNTA_VALIDA = {
    "tipo": "conceptual",
    "pregunta": "Que almacena una variable?",
    "codigo": "",
    "opciones": ["Un valor en memoria", "Un fichero", "Una clase", "Un paquete"],
    "correcta": 0,
    "explicacion": "Una variable guarda un valor en memoria durante la ejecucion.",
}


def test_generar_preguntas_valida_y_descarga_modelo(llm_falso):
    llm_falso["respuestas"] = [_respuesta(json.dumps({"preguntas": [PREGUNTA_VALIDA] * 3}))] * 2
    preguntas = ga.generar_preguntas_clase("# Apuntes\nUna variable almacena un valor.", "Programacion", "Clase_1")

    assert len(preguntas) == 1  # las duplicadas se descartan por id estable
    p = preguntas[0]
    assert p["opciones"][p["correcta"]] == "Un valor en memoria"
    assert llm_falso["chat"][0]["schema"] is ga.SCHEMA_PREGUNTAS
    assert llm_falso["chat"][0]["keep_alive"] == 0


def test_generar_preguntas_json_invalido_lanza_y_libera_vram(llm_falso):
    llm_falso["respuestas"] = [_respuesta("{roto")]
    with pytest.raises(ValueError):
        ga.generar_preguntas_clase("# Apuntes\nContenido.", "Programacion", "Clase_1")
    assert llm_falso["descargas"] == 1


# ---------------------------------------------------------------------------
# Persistencia atómica
# ---------------------------------------------------------------------------
def test_escritura_atomica_texto_y_json(tmp_path):
    archivo_txt = tmp_path / "prueba.txt"
    ga._escribir_texto_atomico(archivo_txt, "linea 1\nlinea 2")
    assert archivo_txt.read_text(encoding="utf-8") == "linea 1\nlinea 2"

    archivo_json = tmp_path / "prueba.json"
    ga._escribir_json_atomico(archivo_json, {"clave": "valor", "num": 42})
    datos = json.loads(archivo_json.read_text(encoding="utf-8"))
    assert datos["clave"] == "valor"
    assert datos["num"] == 42
    # Comprobar que no quedan archivos temporales residuales
    assert list(tmp_path.glob(".*tmp*")) == []


def test_asegurar_meta_invalida_revisada_si_cambia_apunte(tmp_path):
    ruta_apuntes = tmp_path / "clases" / "DAW" / "Tema_1" / "apuntes.md"
    ruta_apuntes.parent.mkdir(parents=True)

    ga.asegurar_meta(ruta_apuntes, "clase", "Contenido Original")
    meta_path = ruta_apuntes.parent / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["revisada"] is False

    # El usuario marca como revisada
    meta["revisada"] = True
    ga._escribir_json_atomico(meta_path, meta)

    # Si se regenera con el mismo contenido, se conserva revisada=True
    ga.asegurar_meta(ruta_apuntes, "clase", "Contenido Original")
    meta2 = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta2["revisada"] is True

    # Si el contenido cambia, vuelve a revisada=False
    ga.asegurar_meta(ruta_apuntes, "clase", "Contenido Modificado y Regenerado")
    meta3 = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta3["revisada"] is False


