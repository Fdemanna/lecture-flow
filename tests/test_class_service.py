"""Tests unitarios para el servicio de gestión y almacenamiento de clases en disco."""
from pathlib import Path
import pytest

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


@pytest.fixture
def fake_root(tmp_path: Path) -> Path:
    """Crea una estructura sintética temporal de clases para testing aislado."""
    clases_dir = tmp_path / "clases"
    clases_dir.mkdir(parents=True, exist_ok=True)

    # Materia 1: Programacion con dos temas
    m1 = clases_dir / "Programacion"
    (m1 / "Tema_1").mkdir(parents=True)
    (m1 / "Tema_1" / "apuntes.md").write_text("# Apuntes Tema 1", encoding="utf-8")
    (m1 / "Tema_1" / "preguntas.json").write_text("[]", encoding="utf-8")

    (m1 / "Tema_2").mkdir(parents=True)
    (m1 / "Tema_2" / "apuntes.md").write_text("# Apuntes Tema 2", encoding="utf-8")

    # Materia 2: Entorno_de_desarrollo con Clase_1
    m2 = clases_dir / "Entorno_de_desarrollo"
    (m2 / "Clase_1").mkdir(parents=True)
    (m2 / "Clase_1" / "apuntes.md").write_text("# Apuntes Entorno", encoding="utf-8")

    return tmp_path


def test_obtener_arbol_clases(fake_root: Path):
    arbol = obtener_arbol_clases(root_dir=fake_root)
    assert len(arbol) == 2
    materias = {m["materia"]: m for m in arbol}
    assert "Programacion" in materias
    assert "Entorno_de_desarrollo" in materias

    prog = materias["Programacion"]
    assert prog["total_clases"] == 2
    clases_prog = {c["id"]: c for c in prog["clases"]}
    assert clases_prog["Tema_1"]["tiene_apuntes"] is True
    assert clases_prog["Tema_1"]["tiene_preguntas"] is True


def test_renombrar_materia_simple(fake_root: Path):
    res = renombrar_materia(fake_root, "Programacion", "Desarrollo_Software")
    assert res["status"] == "ok"
    assert res["fusionada"] is False
    assert (fake_root / "clases" / "Desarrollo_Software").is_dir()
    assert not (fake_root / "clases" / "Programacion").exists()


def test_renombrar_materia_collision_sin_fusion(fake_root: Path):
    # Ya existe Entorno_de_desarrollo
    with pytest.raises(FileExistsError):
        renombrar_materia(fake_root, "Programacion", "Entorno_de_desarrollo", fusionar_si_existe=False)


def test_renombrar_materia_fusion(fake_root: Path):
    # Programacion tiene Tema_1 y Tema_2; Entorno_de_desarrollo tiene Clase_1
    res = renombrar_materia(fake_root, "Programacion", "Entorno_de_desarrollo", fusionar_si_existe=True)
    assert res["status"] == "ok"
    assert res["fusionada"] is True

    destino = fake_root / "clases" / "Entorno_de_desarrollo"
    assert (destino / "Tema_1").is_dir()
    assert (destino / "Tema_2").is_dir()
    assert (destino / "Clase_1").is_dir()
    assert not (fake_root / "clases" / "Programacion").exists()


def test_renombrar_materia_fusion_collision_clases(fake_root: Path):
    # Crear colisión intencional de nombre de clase
    (fake_root / "clases" / "Entorno_de_desarrollo" / "Tema_1").mkdir(parents=True)

    with pytest.raises(FileExistsError, match="Colisión al fusionar"):
        renombrar_materia(fake_root, "Programacion", "Entorno_de_desarrollo", fusionar_si_existe=True)


def test_renombrar_clase(fake_root: Path):
    res = renombrar_clase(fake_root, "Programacion", "Tema_1", "Tema_1_Introduccion")
    assert res["status"] == "ok"
    assert (fake_root / "clases" / "Programacion" / "Tema_1_Introduccion").is_dir()
    assert not (fake_root / "clases" / "Programacion" / "Tema_1").exists()


def test_mover_clase(fake_root: Path):
    res = mover_clase(fake_root, "Programacion", "Tema_1", "Entorno_de_desarrollo")
    assert res["status"] == "ok"
    assert (fake_root / "clases" / "Entorno_de_desarrollo" / "Tema_1").is_dir()
    assert not (fake_root / "clases" / "Programacion" / "Tema_1").exists()


def test_mover_clase_a_nueva_asignatura(fake_root: Path):
    res = mover_clase(fake_root, "Programacion", "Tema_2", "Bases_de_Datos")
    assert res["status"] == "ok"
    assert (fake_root / "clases" / "Bases_de_Datos" / "Tema_2").is_dir()
    assert not (fake_root / "clases" / "Programacion" / "Tema_2").exists()


def test_eliminar_clase(fake_root: Path):
    res = eliminar_clase(fake_root, "Programacion", "Tema_1")
    assert res["status"] == "ok"
    assert not (fake_root / "clases" / "Programacion" / "Tema_1").exists()
    assert (fake_root / "clases" / "Programacion" / "Tema_2").exists()


def test_eliminar_materia(fake_root: Path):
    res = eliminar_materia(fake_root, "Programacion")
    assert res["status"] == "ok"
    assert not (fake_root / "clases" / "Programacion").exists()


def test_leer_y_guardar_apuntes(fake_root: Path):
    info = leer_apuntes_clase(fake_root, "Programacion", "Tema_1")
    assert info["existe"] is True
    assert "# Apuntes Tema 1" in info["contenido"]

    guardar_apuntes_clase(fake_root, "Programacion", "Tema_1", "# Nuevos Apuntes")
    actualizado = leer_apuntes_clase(fake_root, "Programacion", "Tema_1")
    assert actualizado["contenido"] == "# Nuevos Apuntes"


def test_seguridad_path_traversal(fake_root: Path):
    with pytest.raises(ValueError, match="Path Traversal"):
        renombrar_materia(fake_root, "../../../etc", "Malicioso")

    with pytest.raises(ValueError, match="Path Traversal"):
        mover_clase(fake_root, "Programacion", "Tema_1", "../../../tmp")


def test_obtener_arbol_expone_titulo_clase(fake_root: Path):
    d = fake_root / "clases" / "Programacion"
    (d / "Tema_1" / "meta.json").write_text('{"titulo_clase": "  Bucles y condicionales "}', encoding="utf-8")
    (d / "Tema_2" / "meta.json").write_text("{json roto", encoding="utf-8")
    arbol = {m["materia"]: m for m in obtener_arbol_clases(root_dir=fake_root)}
    clases = {c["id"]: c for c in arbol["Programacion"]["clases"]}
    assert clases["Tema_1"]["titulo_clase"] == "Bucles y condicionales"
    assert clases["Tema_2"]["titulo_clase"] is None
    assert arbol["Entorno_de_desarrollo"]["clases"][0]["titulo_clase"] is None
    assert clases["Tema_1"]["nombre"] == "Tema 1"
