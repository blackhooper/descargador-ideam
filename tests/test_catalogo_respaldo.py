"""Si el IDEAM no responde, la lista de variables sale de una lista guardada y nunca queda en blanco."""
import os
from unittest import mock

from modules import ideam_parameters as p


def _sin_respaldos(monkeypatch, tmp_path):
    monkeypatch.setattr(p, "_COPIA_CATALOGO", str(tmp_path / "no_existe.json"))
    monkeypatch.setattr(p, "_ULTIMO_BUENO", {})
    monkeypatch.setitem(p.ESTADO_CATALOGO, "fallo_t", 0.0)
    monkeypatch.setitem(p.ESTADO_CATALOGO, "respaldo", False)


def test_lista_base_del_repositorio_cuando_el_portal_cae_y_no_hay_nada_guardado(monkeypatch, tmp_path):
    _sin_respaldos(monkeypatch, tmp_path)
    assert os.path.exists(p._CATALOGO_BASE)
    with mock.patch.object(p, "_parametros_del_portal_en_vivo", side_effect=RuntimeError("caido")):
        variables, parametros = p._parametros_del_portal()
    assert len(variables) > 10 and parametros
    assert p.ESTADO_CATALOGO["respaldo"] is True


def test_portal_vivo_apaga_el_aviso_y_guarda_la_lista(monkeypatch, tmp_path):
    _sin_respaldos(monkeypatch, tmp_path)
    vivo = ([{"IdVariable": 1, "Nombre": "X"}], {1: []})
    with mock.patch.object(p, "_parametros_del_portal_en_vivo", return_value=vivo):
        assert p._parametros_del_portal() == vivo
    assert p.ESTADO_CATALOGO["respaldo"] is False
    assert os.path.exists(p._COPIA_CATALOGO)


def test_no_insiste_con_el_portal_durante_un_minuto(monkeypatch, tmp_path):
    _sin_respaldos(monkeypatch, tmp_path)
    vivo = mock.Mock(side_effect=RuntimeError("caido"))
    with mock.patch.object(p, "_parametros_del_portal_en_vivo", vivo):
        p._parametros_del_portal()
        p._parametros_del_portal()
    assert vivo.call_count == 1
