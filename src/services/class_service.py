"""Servicio de lectura y gestión para el árbol de asignaturas y clases de LectureFlow."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Optional, List, Dict, Any

from src.orchestrator import normalizar_nombre, es_ruta_segura

ROOT_DIR_DEFECTO = Path(__file__).resolve().parent.parent.parent


def _leer_titulo_clase(d_clase: Path) -> Optional[str]:
    """Devuelve 'titulo_clase' de meta.json, o None si falta, está vacío o el JSON es inválido."""
    ruta_meta = d_clase / "meta.json"
    if not ruta_meta.is_file():
        return None
    try:
        datos = json.loads(ruta_meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    titulo = datos.get("titulo_clase") if isinstance(datos, dict) else None
    return titulo.strip() if isinstance(titulo, str) and titulo.strip() else None


def obtener_arbol_clases(root_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Escanea el directorio 'clases/' y devuelve la jerarquía de materias y temas.

    Parámetros
    ----------
    root_dir:
        Ruta raíz del proyecto. Si no se especifica, se utiliza el directorio raíz
        por defecto del repositorio.

    Devuelve
    --------
    List[Dict[str, Any]]
        Lista de materias ordenadas alfabéticamente con la información de sus clases
        y el estado de los artefactos generados (apuntes.md, preguntas.json).
    """
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    if not carpeta_clases.exists() or not carpeta_clases.is_dir():
        return []

    arbol: List[Dict[str, Any]] = []

    directorios_materias = sorted([
        d for d in carpeta_clases.iterdir()
        if d.is_dir() and not d.name.startswith(".")
    ], key=lambda x: x.name.lower())

    for d_materia in directorios_materias:
        nombre_materia = d_materia.name
        nombre_materia_legible = nombre_materia.replace("_", " ")

        directorios_clases = sorted([
            c for c in d_materia.iterdir()
            if c.is_dir() and not c.name.startswith(".")
        ], key=lambda x: x.name.lower())

        lista_clases: List[Dict[str, Any]] = []
        for d_clase in directorios_clases:
            nombre_clase = d_clase.name
            nombre_clase_legible = nombre_clase.replace("_", " ")

            tiene_apuntes = (d_clase / "apuntes.md").is_file()
            tiene_preguntas = (d_clase / "preguntas.json").is_file()
            tiene_transcripcion = (
                (d_clase / "transcripcion.json").is_file() or
                (d_clase / "transcripcion.txt").is_file()
            )

            lista_clases.append({
                "id": nombre_clase,
                "nombre": nombre_clase_legible,
                "titulo_clase": _leer_titulo_clase(d_clase),
                "tiene_apuntes": tiene_apuntes,
                "tiene_preguntas": tiene_preguntas,
                "tiene_transcripcion": tiene_transcripcion,
                "ruta_relativa": f"clases/{nombre_materia}/{nombre_clase}",
            })

        arbol.append({
            "materia": nombre_materia,
            "materia_nombre": nombre_materia_legible,
            "total_clases": len(lista_clases),
            "clases": lista_clases,
        })

    return arbol


def _validar_identificador_seguro(*nombres: str) -> None:
    """Verifica que ningún identificador contenga secuencias de escape como '..' o separadores de ruta."""
    for nombre in nombres:
        if not nombre or not isinstance(nombre, str):
            continue
        if ".." in nombre or "/" in nombre or "\\" in nombre:
            raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")


def renombrar_materia(
    root_dir: Optional[Path],
    nombre_actual: str,
    nuevo_nombre: str,
    fusionar_si_existe: bool = False,
) -> Dict[str, Any]:
    """Renombra una carpeta de asignatura existente dentro de 'clases/'.

    Valida la seguridad de la ruta y normaliza el identificador para prevenir
    ataques de Path Traversal o caracteres problemáticos.
    Si fusionar_si_existe es True y la carpeta destino ya existe, traslada
    todas las clases que no colisionen y limpia la carpeta origen.
    """
    _validar_identificador_seguro(nombre_actual, nuevo_nombre)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_actual = normalizar_nombre(nombre_actual.strip())
    slug_nuevo = normalizar_nombre(nuevo_nombre.strip())

    if not slug_actual or not slug_nuevo:
        raise ValueError("Los nombres de materia no pueden estar vacíos ni contener sólo caracteres inválidos.")

    ruta_origen = carpeta_clases / slug_actual
    ruta_destino = carpeta_clases / slug_nuevo

    if not es_ruta_segura(ruta_origen, carpeta_clases) or not es_ruta_segura(ruta_destino, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_origen.exists() or not ruta_origen.is_dir():
        raise FileNotFoundError(f"La materia '{slug_actual}' no existe en el sistema.")

    if ruta_destino.exists() and ruta_destino.resolve() != ruta_origen.resolve():
        if not fusionar_si_existe:
            raise FileExistsError(f"Ya existe una asignatura con el nombre '{slug_nuevo}'.")

        # Fusión atómica: mover todas las clases de origen a destino
        clases_a_mover = [
            c for c in ruta_origen.iterdir()
            if c.is_dir() and not c.name.startswith(".")
        ]
        for c in clases_a_mover:
            destino_clase = ruta_destino / c.name
            if destino_clase.exists():
                raise FileExistsError(
                    f"Colisión al fusionar: ya existe la clase '{c.name}' en la asignatura '{slug_nuevo}'."
                )

        for c in clases_a_mover:
            shutil.move(str(c), str(ruta_destino / c.name))

        # Limpiar directorio origen residual
        shutil.rmtree(str(ruta_origen))

        return {
            "status": "ok",
            "fusionada": True,
            "materia_anterior": slug_actual,
            "materia_nueva": slug_nuevo,
            "materia_nombre": slug_nuevo.replace("_", " "),
            "mensaje": f"Asignatura '{slug_actual}' fusionada con éxito en '{slug_nuevo}'.",
        }

    if ruta_destino.resolve() != ruta_origen.resolve():
        ruta_origen.rename(ruta_destino)

    return {
        "status": "ok",
        "fusionada": False,
        "materia_anterior": slug_actual,
        "materia_nueva": slug_nuevo,
        "materia_nombre": slug_nuevo.replace("_", " "),
        "mensaje": f"Asignatura renombrada con éxito a '{slug_nuevo}'.",
    }


def renombrar_clase(
    root_dir: Optional[Path],
    materia: str,
    clase_actual: str,
    nuevo_nombre: str,
) -> Dict[str, Any]:
    """Renombra una clase existente dentro de su asignatura en 'clases/'."""
    _validar_identificador_seguro(materia, clase_actual, nuevo_nombre)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_materia = normalizar_nombre(materia.strip())
    slug_actual = normalizar_nombre(clase_actual.strip())
    slug_nuevo = normalizar_nombre(nuevo_nombre.strip())

    if not slug_materia or not slug_actual or not slug_nuevo:
        raise ValueError("Los identificadores de materia y clase no pueden estar vacíos.")

    ruta_materia = carpeta_clases / slug_materia
    ruta_origen = ruta_materia / slug_actual
    ruta_destino = ruta_materia / slug_nuevo

    if not es_ruta_segura(ruta_origen, carpeta_clases) or not es_ruta_segura(ruta_destino, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_origen.exists() or not ruta_origen.is_dir():
        raise FileNotFoundError(f"La clase '{slug_actual}' no existe en '{slug_materia}'.")

    if ruta_destino.exists() and ruta_destino.resolve() != ruta_origen.resolve():
        raise FileExistsError(f"Ya existe una clase con el nombre '{slug_nuevo}' en '{slug_materia}'.")

    if ruta_destino.resolve() != ruta_origen.resolve():
        shutil.move(str(ruta_origen), str(ruta_destino))

    return {
        "status": "ok",
        "materia": slug_materia,
        "clase_anterior": slug_actual,
        "clase_nueva": slug_nuevo,
        "clase_nombre": slug_nuevo.replace("_", " "),
        "mensaje": f"Clase renombrada con éxito a '{slug_nuevo}'.",
    }


def mover_clase(
    root_dir: Optional[Path],
    materia_origen: str,
    clase: str,
    materia_destino: str,
) -> Dict[str, Any]:
    """Mueve una clase de una asignatura a otra dentro de 'clases/'."""
    _validar_identificador_seguro(materia_origen, clase, materia_destino)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_origen = normalizar_nombre(materia_origen.strip())
    slug_clase = normalizar_nombre(clase.strip())
    slug_destino = normalizar_nombre(materia_destino.strip())

    if not slug_origen or not slug_clase or not slug_destino:
        raise ValueError("Los identificadores de materia y clase no pueden estar vacíos.")

    if slug_origen == slug_destino:
        return {
            "status": "noop",
            "materia": slug_destino,
            "clase": slug_clase,
            "mensaje": "La clase ya pertenece a esa asignatura.",
        }

    dir_origen = carpeta_clases / slug_origen / slug_clase
    dir_mat_destino = carpeta_clases / slug_destino
    dir_destino = dir_mat_destino / slug_clase

    if not es_ruta_segura(dir_origen, carpeta_clases) or not es_ruta_segura(dir_destino, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not dir_origen.exists() or not dir_origen.is_dir():
        raise FileNotFoundError(f"La clase '{slug_clase}' no existe en '{slug_origen}'.")

    if dir_destino.exists():
        raise FileExistsError(f"Ya existe una clase llamada '{slug_clase}' en la asignatura '{slug_destino}'.")

    dir_mat_destino.mkdir(parents=True, exist_ok=True)
    shutil.move(str(dir_origen), str(dir_destino))

    return {
        "status": "ok",
        "materia_origen": slug_origen,
        "materia_destino": slug_destino,
        "clase": slug_clase,
        "mensaje": f"Clase '{slug_clase}' movida con éxito a '{slug_destino}'.",
    }


def eliminar_clase(
    root_dir: Optional[Path],
    materia: str,
    clase: str,
) -> Dict[str, Any]:
    """Elimina permanentemente una clase y todos sus archivos en 'clases/'."""
    _validar_identificador_seguro(materia, clase)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_materia = normalizar_nombre(materia.strip())
    slug_clase = normalizar_nombre(clase.strip())

    if not slug_materia or not slug_clase:
        raise ValueError("Identificadores de materia o clase no válidos.")

    ruta_clase = carpeta_clases / slug_materia / slug_clase

    if not es_ruta_segura(ruta_clase, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_clase.exists() or not ruta_clase.is_dir():
        raise FileNotFoundError(f"La clase '{slug_clase}' no existe en '{slug_materia}'.")

    shutil.rmtree(str(ruta_clase))

    return {
        "status": "ok",
        "materia": slug_materia,
        "clase_eliminada": slug_clase,
        "mensaje": f"Clase '{slug_clase}' eliminada correctamente de '{slug_materia}'.",
    }


def eliminar_materia(
    root_dir: Optional[Path],
    nombre_materia: str,
) -> Dict[str, Any]:
    """Elimina permanentemente una asignatura y todas sus clases en 'clases/'."""
    _validar_identificador_seguro(nombre_materia)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_materia = normalizar_nombre(nombre_materia.strip())
    if not slug_materia:
        raise ValueError("Nombre de materia no válido.")

    ruta_materia = carpeta_clases / slug_materia

    if not es_ruta_segura(ruta_materia, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_materia.exists() or not ruta_materia.is_dir():
        raise FileNotFoundError(f"La materia '{slug_materia}' no existe.")

    shutil.rmtree(ruta_materia)

    return {
        "status": "ok",
        "materia_eliminada": slug_materia,
        "mensaje": f"Asignatura '{slug_materia}' eliminada correctamente.",
    }


def leer_apuntes_clase(
    root_dir: Optional[Path],
    materia: str,
    clase: str,
) -> Dict[str, Any]:
    """Lee el archivo 'apuntes.md' de una clase específica de forma segura."""
    _validar_identificador_seguro(materia, clase)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_materia = normalizar_nombre(materia.strip())
    slug_clase = normalizar_nombre(clase.strip())

    if not slug_materia or not slug_clase:
        raise ValueError("Identificadores de materia o clase no válidos.")

    ruta_clase = carpeta_clases / slug_materia / slug_clase
    ruta_apuntes = ruta_clase / "apuntes.md"

    if not es_ruta_segura(ruta_apuntes, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_clase.exists() or not ruta_clase.is_dir():
        raise FileNotFoundError(f"La clase '{slug_clase}' no existe en la materia '{slug_materia}'.")

    if not ruta_apuntes.exists():
        return {
            "contenido": "",
            "existe": False,
            "ultima_modificacion": None,
        }

    stat = ruta_apuntes.stat()
    import datetime
    ultima_modificacion = datetime.datetime.fromtimestamp(
        stat.st_mtime, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")

    contenido = ruta_apuntes.read_text(encoding="utf-8")
    return {
        "contenido": contenido,
        "existe": True,
        "ultima_modificacion": ultima_modificacion,
    }


def guardar_apuntes_clase(
    root_dir: Optional[Path],
    materia: str,
    clase: str,
    contenido: str,
) -> Dict[str, Any]:
    """Guarda 'apuntes.md' de forma atómica usando un archivo temporal y reemplazo."""
    _validar_identificador_seguro(materia, clase)
    base = Path(root_dir) if root_dir is not None else ROOT_DIR_DEFECTO
    carpeta_clases = base / "clases"

    slug_materia = normalizar_nombre(materia.strip())
    slug_clase = normalizar_nombre(clase.strip())

    if not slug_materia or not slug_clase:
        raise ValueError("Identificadores de materia o clase no válidos.")

    ruta_clase = carpeta_clases / slug_materia / slug_clase
    ruta_apuntes = ruta_clase / "apuntes.md"

    if not es_ruta_segura(ruta_apuntes, carpeta_clases):
        raise ValueError("Violación de seguridad de rutas (Path Traversal detectado).")

    if not ruta_clase.exists() or not ruta_clase.is_dir():
        raise FileNotFoundError(f"La clase '{slug_clase}' no existe en la materia '{slug_materia}'.")

    ruta_tmp = ruta_clase / ".apuntes.md.tmp"
    try:
        ruta_tmp.write_text(contenido, encoding="utf-8")
        ruta_tmp.replace(ruta_apuntes)
    finally:
        if ruta_tmp.exists():
            ruta_tmp.unlink(missing_ok=True)

    stat = ruta_apuntes.stat()
    import datetime
    ultima_modificacion = datetime.datetime.fromtimestamp(
        stat.st_mtime, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")

    return {
        "status": "ok",
        "mensaje": "Apuntes actualizados correctamente",
        "ultima_modificacion": ultima_modificacion,
    }
