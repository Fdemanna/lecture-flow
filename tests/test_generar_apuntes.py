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




# ---------------------------------------------------------------------------
# Título automático de clase (titulo_clase en meta.json)
# ---------------------------------------------------------------------------
def test_deducir_titulo_prioriza_idea_clave():
    hechos = {"conceptos": [{"termino": "Clave primaria"}],
              "ideas_clave": [{"texto": "  el modelo relacional organiza los datos en tablas.  "}]}
    assert ga.deducir_titulo_clase(hechos, "Clase_3") == "El modelo relacional organiza los datos en tablas"


def test_deducir_titulo_usa_concepto_si_no_hay_ideas():
    hechos = {"conceptos": [{"termino": ""}, {"termino": "clave primaria"}], "ideas_clave": []}
    assert ga.deducir_titulo_clase(hechos, "Clase_3") == "Clave primaria"


def test_deducir_titulo_recorta_sin_partir_palabras():
    texto = "Una idea clave sintética muy larga que describe el funcionamiento completo del bucle for anidado"
    titulo = ga.deducir_titulo_clase({"ideas_clave": [{"texto": texto}]}, "X")
    assert len(titulo) <= ga.MAX_CHARS_TITULO
    assert texto.startswith(titulo) and texto[len(titulo)] == " "


@pytest.mark.parametrize("hechos", [{}, None, {"ideas_clave": "no-lista", "conceptos": [None, 3]}])
def test_deducir_titulo_fallback_carpeta(hechos):
    assert ga.deducir_titulo_clase(hechos, "Tema_1_Bases_de_datos") == "Tema 1 Bases de datos"


def test_asegurar_meta_actualiza_titulo_salvo_manual(tmp_path):
    ruta_apuntes = tmp_path / "clases" / "DAW" / "Tema_1" / "apuntes.md"
    ruta_apuntes.parent.mkdir(parents=True)
    meta_path = ruta_apuntes.parent / "meta.json"

    ga.asegurar_meta(ruta_apuntes, "clase", "A", titulo_auto="Titulo uno")
    assert json.loads(meta_path.read_text(encoding="utf-8"))["titulo_clase"] == "Titulo uno"

    # Regenerar sin título manual: se refresca
    ga.asegurar_meta(ruta_apuntes, "clase", "B", titulo_auto="Titulo dos")
    assert json.loads(meta_path.read_text(encoding="utf-8"))["titulo_clase"] == "Titulo dos"

    # Título editado a mano: se respeta
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.update({"titulo_clase": "Mi titulo", "titulo_manual": True, "ajena": 1})
    ga._escribir_json_atomico(meta_path, meta)
    ga.asegurar_meta(ruta_apuntes, "clase", "C", titulo_auto="Titulo tres")
    final = json.loads(meta_path.read_text(encoding="utf-8"))
    assert final["titulo_clase"] == "Mi titulo" and final["ajena"] == 1

    # Sin titulo_auto (llamadas antiguas) no se borra
    ga.asegurar_meta(ruta_apuntes, "clase", "D")
    assert json.loads(meta_path.read_text(encoding="utf-8"))["titulo_clase"] == "Mi titulo"


def test_migrar_titulos_antiguos_idempotente(tmp_path):
    clases = tmp_path / "clases" / "DAW"
    con_hechos = clases / "Clase_1"
    sin_hechos = clases / "Clase_2_Intro"
    con_titulo = clases / "Clase_3"
    corrupto = clases / "Clase_4"
    vacia = clases / "Clase_5"
    for d in (con_hechos, sin_hechos, con_titulo, corrupto, vacia):
        d.mkdir(parents=True)
    (con_hechos / "meta.json").write_text(json.dumps({"revisada": True, "apuntes_sha1": "abc"}), encoding="utf-8")
    (con_hechos / "apuntes_hechos.json").write_text(
        json.dumps({"ideas_clave": [{"texto": "Idea sintética de prueba"}]}), encoding="utf-8")
    (sin_hechos / "meta.json").write_text("{}", encoding="utf-8")
    (con_titulo / "meta.json").write_text(json.dumps({"titulo_clase": "Previo"}), encoding="utf-8")
    (corrupto / "apuntes.md").write_text("# x", encoding="utf-8")
    (corrupto / "apuntes_hechos.json").write_text("{no json", encoding="utf-8")

    assert ga.migrar_titulos_antiguos(tmp_path) == 3
    leer = lambda d: json.loads((d / "meta.json").read_text(encoding="utf-8"))
    assert leer(con_hechos) == {"revisada": True, "apuntes_sha1": "abc", "titulo_clase": "Idea sintética de prueba"}
    assert leer(sin_hechos)["titulo_clase"] == "Clase 2 Intro"
    assert leer(con_titulo) == {"titulo_clase": "Previo"}
    assert leer(corrupto)["titulo_clase"] == "Clase 4"
    assert not (vacia / "meta.json").exists()

    assert ga.migrar_titulos_antiguos(tmp_path) == 0


def test_deducir_titulo_ignora_ideas_narrativas_del_aula():
    hechos = {"ideas_clave": [{"texto": "El docente comenta la planificación"},
                              {"texto": "Hoy se repasan ejercicios"},
                              {"texto": "Las variables almacenan datos en memoria"}]}
    assert ga.deducir_titulo_clase(hechos, "X") == "Las variables almacenan datos en memoria"
    solo_narrativas = {"ideas_clave": [{"texto": "El profesor saluda"}], "conceptos": [{"termino": "Variable"}]}
    assert ga.deducir_titulo_clase(solo_narrativas, "X") == "Variable"


def test_deducir_titulo_no_termina_en_palabra_vacia():
    texto = "Una base de datos es un sistema donde se almacenan datos en forma estructurada y persistente"
    titulo = ga.deducir_titulo_clase({"ideas_clave": [{"texto": texto}]}, "X")
    assert titulo == "Una base de datos es un sistema donde se almacenan datos"


def test_migrar_titulos_forzar_respeta_manual(tmp_path):
    d_auto = tmp_path / "clases" / "DAW" / "Clase_1"
    d_manual = tmp_path / "clases" / "DAW" / "Clase_2"
    for d in (d_auto, d_manual):
        d.mkdir(parents=True)
        (d / "apuntes_hechos.json").write_text(
            json.dumps({"ideas_clave": [{"texto": "Idea nueva sintética"}]}), encoding="utf-8")
    (d_auto / "meta.json").write_text(json.dumps({"titulo_clase": "Viejo"}), encoding="utf-8")
    (d_manual / "meta.json").write_text(json.dumps({"titulo_clase": "Mio", "titulo_manual": True}), encoding="utf-8")

    assert ga.migrar_titulos_antiguos(tmp_path) == 0
    assert ga.migrar_titulos_antiguos(tmp_path, forzar=True) == 1
    assert json.loads((d_auto / "meta.json").read_text(encoding="utf-8"))["titulo_clase"] == "Idea nueva sintética"
    assert json.loads((d_manual / "meta.json").read_text(encoding="utf-8"))["titulo_clase"] == "Mio"
    assert ga.migrar_titulos_antiguos(tmp_path, forzar=True) == 0
