"""Teste do painel e da API com provedor local simulado: python -m tests.check_ai."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch


SCHEMATIC_REFERENCE = "No esquema, U1.6 deve ter 3,3 V em standby"


class Provider(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == "/v1/models"
        if self.headers.get("Authorization") != "Bearer chave-de-teste":
            self.send_error(401)
            return
        data = json.dumps({"data": [{"id": "openai/modelo-teste"}, {"id": "combo-teste", "owned_by": "combo"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        assert self.headers["Authorization"] == "Bearer chave-de-teste"
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "combo-teste" and request["stream"] is False
        report, context = request["messages"][-1]["content"].split("\nPontos reais desta placa: ")
        assert "não liga" in report or "0,3 Ω" in report
        assert ".brd" not in context and "chave-de-teste" not in context
        points = json.loads(context)
        red = next(p["id"] for p in points if not p["terra"])
        black = next(p["id"] for p in points if p["terra"])
        if "0,3 Ω" in report:
            assert any("não liga" in m["content"] for m in request["messages"][1:-1])
        measurement = {"modo": "resistencia", "vermelha": red, "preta": black, "faixa_ohms": 20_000,
                       "referencia_usuario": "No esquema, VCC e GND medem 999 Ω.", "objetivo": "Informe a leitura."}
        if SCHEMATIC_REFERENCE in report:
            red = next(p["id"] for p in points if p["pad"] == "U1.6")
            measurement.update(modo="tensao_dc", vermelha=red, referencia_usuario=SCHEMATIC_REFERENCE)
        content = {"orientacao": "Meça com a placa desligada.", "medicoes": [measurement,
                   dict(measurement, vermelha=999999), dict(measurement, modo="tensao_dc", vermelha=black, preta=red)]}
        data = json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    with TemporaryDirectory() as config, HTTPServer(("127.0.0.1", 0), Provider) as server:
        os.environ.update(XDG_CONFIG_HOME=config, XDG_DATA_HOME=config, NINEROUTER_MODEL="combo-teste",
                          NINEROUTER_URL=f"http://127.0.0.1:{server.server_port}", NINEROUTER_KEY="chave-de-teste")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import gdtech_boardview  # noqa: F401 — configura Qt/OpenGL antes dos imports
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QColor, QImage, QPainter
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QComboBox, QDialogButtonBox, QLabel, QLineEdit, QPushButton
        from gdboard.ai import Measurement, expected_reading, meter_range, user_reference
        from gdboard.ai_panel import AssistantPanel, paint_measurements
        from gdboard.main import MainWindow, load_prefs

        assert "20 V no seletor" in meter_range(Measurement("tensao_dc", 0, 1, ""), "PCIE_12V")
        assert "Sem tensão nominal" in meter_range(Measurement("tensao_dc", 0, 1, ""), "VCC")
        assert "200 Ω" in meter_range(Measurement("resistencia", 0, 1, ""), "VIN")
        assert "não há faixa numérica" in meter_range(Measurement("diodo", 0, 1, ""), "VIN")
        sample = SimpleNamespace(net=[0, 1], nets=["PP1V05", "GND"], part=[0, 0], net_is_nc=[False, False],
                                 parts=[SimpleNamespace(name="R1", mfg="4K7 0402", pins=[0, 1])])
        assert "1,05 V nominal" in expected_reading(sample, Measurement("tensao_dc", 0, 1, ""))
        sample.nets[0] = "12V_5V"
        assert "Tensão não identificada" in expected_reading(sample, Measurement("tensao_dc", 0, 1, ""))
        assert "4,7 kΩ nominal" in expected_reading(sample, Measurement("resistencia", 0, 1, ""))
        reading = "Li 0,3 Ω entre R1.1 e GND"
        pad = {"pad": "R1.1", "rede": "VCC", "terra": False}
        ground = {"pad": "TP.1", "rede": "GND", "terra": True}
        assert not user_reference(reading, [reading], pad, ground, "resistencia")
        other_pin = "No esquema R1.2 tem 3,3 V"
        assert not user_reference(other_pin, [other_pin], pad, ground, "tensao_dc")

        def wait_for(condition):
            for _ in range(100):
                if condition():
                    return
                QTest.qWait(50)
            raise AssertionError("Tempo limite aguardando a placa ou a resposta")

        def check_target(canvas, color):
            image = QImage(canvas.size(), QImage.Format_ARGB32)
            image.fill(0)
            with QPainter(image) as painter:
                paint_measurements(canvas, painter)
            assert image.pixelColor(canvas.width() // 2, canvas.height() // 2) == QColor(color)

        Thread(target=server.serve_forever, daemon=True).start()
        keys = {}

        def keyring(endpoint, key=None):
            if key is not None:
                keys[endpoint] = key
            return keys.get(endpoint, "")

        mock_keyring = patch("gdboard.ai_panel.router_key", keyring)
        mock_keyring.start()
        try:
            app = QApplication(["gdtech-boardview"])
            window = MainWindow()
            window._force_cpu = app.platformName() == "offscreen"
            window.show()
            window.open_paths([str(Path(__file__).with_name("samples") / "plain.brd")])
            wait_for(lambda: window.board is not None)
            assert not window.ai_win.isVisible()
            canvas_size = window.canvas.size()
            window._show_ai()
            panel = window.ai_panel
            assert panel.window() is window.ai_win and window.ai_win.parentWidget() is None
            assert window.ai_win.isVisible() and "plain.brd" in window.ai_win.windowTitle()
            assert window.canvas.size() == canvas_size
            if sys.platform == "linux":
                expected = os.environ.pop("NINEROUTER_KEY")

                def select_model():
                    dialog = app.activeModalWidget()
                    picker = next(combo for combo in dialog.findChildren(QComboBox) if combo.isEditable())
                    fetch = next(button for button in dialog.findChildren(QPushButton) if button.text() == "Listar modelos")
                    fetch.click()
                    wait_for(fetch.isEnabled)
                    assert any("HTTP 401" in label.text() for label in dialog.findChildren(QLabel))
                    token = next(field for field in dialog.findChildren(QLineEdit)
                                 if field.echoMode() == QLineEdit.Password)
                    QTest.keyClicks(token, expected)
                    picker.setEditText("rascunho-manual")
                    fetch.click()
                    wait_for(fetch.isEnabled)
                    assert picker.currentText() == "rascunho-manual"
                    assert [picker.itemText(i) for i in range(picker.count())] == ["combo-teste", "openai/modelo-teste"]
                    picker.hidePopup()
                    picker.setCurrentIndex(0)
                    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()

                QTimer.singleShot(0, select_model)
                panel.configure()
                assert panel.config("9Router")[1] == "combo-teste"
                reopened = AssistantPanel(window)
                endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
                assert reopened.api_key("9Router", endpoint) == expected
                assert not reopened.api_key("9Router", "https://example.invalid/v1/chat/completions")
                assert all(expected != window.settings.value(key) for key in window.settings.allKeys())
                reopened.deleteLater()
            panel.question.setText("A placa não liga. Onde medir?")
            panel.send_button.click()
            wait_for(lambda: panel.reply is None)
            assert panel.steps.count() == 1, panel.status.text()
            assert len(window.canvas.ai_marks) == 2
            assert {mark[2] for mark in window.canvas.ai_marks} == {"P1", "V1"}
            assert "2 medição(ões) descartada(s)" in panel.answer.toPlainText()
            panel.steps.setCurrentRow(0)
            details = panel.measurement.toPlainText()
            assert "Escala:" in details and "20 kΩ" in details
            assert "Valor esperado: Sem valor esperado confirmado" in details and "999 Ω" not in details
            assert "Preta (COM) — P1: pad" in details and "Vermelha (V/Ω) — V1: pad" in details
            # O compositor pode pausar a animação quando a janela separada cobre a placa.
            window.canvas.opts.smooth = False
            panel.red_button.click()
            red = window.canvas.sel_pin
            assert window.canvas.ai_focus == (red, "V", "V1")
            pad = window.board
            assert (window.canvas.t_cx, window.canvas.t_cy) == (pad.pad_x[red], pad.pad_y[red])
            check_target(window.canvas, "#ff7777")
            panel.black_button.click()
            black = window.canvas.sel_pin
            assert black != red and pad.net_is_gnd[pad.net[black]]
            assert window.canvas.ai_focus == (black, "P", "P1")
            assert (window.canvas.t_cx, window.canvas.t_cy) == (pad.pad_x[black], pad.pad_y[black])
            check_target(window.canvas, "#ffffff")
            panel.show_all_button.click()
            assert window.canvas.ai_focus is None and len(window.canvas.ai_marks) == 2

            panel.question.setText(f"Li 0,3 Ω. {SCHEMATIC_REFERENCE}. O que faço agora?")
            panel.send()
            wait_for(lambda: panel.reply is None)
            assert "Li 0,3 Ω" in panel.answer.toPlainText()
            assert f"Valor esperado: Referência informada por você: “{SCHEMATIC_REFERENCE}”" in panel.measurement.toPlainText()
            panel.question.setText("Rascunho da placa")
            window._set_pref("ai_interface", "dock")
            assert window.ai_dock.isVisible() and not window.ai_win.isVisible()
            assert panel.window() is window and "Li 0,3 Ω" in panel.answer.toPlainText()
            assert panel.question.text() == "Rascunho da placa"
            assert load_prefs(window.settings)["ai_interface"] == "dock"
            window._set_pref("ai_interface", "window")
            assert panel.window() is window.ai_win and window.ai_win.isVisible() and not window.ai_dock.isVisible()
            window.ai_win.close()
            assert window.isVisible() and not window.ai_win.isVisible()
            window._show_ai()
            assert "Li 0,3 Ω" in panel.answer.toPlainText()
            window.go_home()
            assert panel.steps.count() == 0
            window.tabbar.setCurrentIndex(1)
            assert panel.steps.count() == 1
            panel.reset()
            assert not window.canvas.ai_marks and window.canvas.ai_focus is None
            window.close()
        finally:
            mock_keyring.stop()
            server.shutdown()
        print("Assistente: consulta, retorno, marcações, validação e conversa por aba OK.")


if __name__ == "__main__":
    main()
