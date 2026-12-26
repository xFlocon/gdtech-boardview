"""Painel de diagnóstico, com medições clicáveis e conversa por placa."""
import json
import os
import sys
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary

from PySide6.QtCore import QPointF, QRectF, Qt, QUrl
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget)

from .ai import MODES, PROVIDERS, SYSTEM, api_endpoint, candidates, chat_endpoint, diagnosis, expected_reading, meter_range
from .ai_keyring import router_key
from .parsers import BOTH, BOTTOM, TOP


def provider_request(endpoint, token):
    request = QNetworkRequest(QUrl(endpoint))
    request.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy)
    request.setTransferTimeout(45_000)
    if token:
        request.setRawHeader(b"Authorization", f"Bearer {token}".encode())
    return request


@dataclass
class Conversation:
    history: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    text: str = ""
    draft: str = ""


def measurement_text(board, step, number):
    def location(pin):
        side = {TOP: "superior", BOTTOM: "inferior"}.get(int(board.side[pin]), "ambos")
        return f"pad {board.pin_label(pin)} · rede {board.nets[int(board.net[pin])]} · lado {side}"

    net = board.nets[int(board.net[step.red])]
    return (f"{number}. {MODES[step.mode]}\nEscala: {meter_range(step, net)}\n"
            f"Valor esperado: {expected_reading(board, step)}\n"
            f"Preta (COM) — P{number}: {location(step.black)}\n"
            f"Vermelha (V/Ω) — V{number}: {location(step.red)}\n{step.purpose}")


def paint_measurements(canvas, painter):
    board = canvas.board
    if not canvas.ai_marks or board is None:
        return
    painter.save()
    marks = [canvas.ai_focus] if canvas.ai_focus is not None else canvas.ai_marks
    for pin, role, label in marks:
        side = int(board.side[pin])
        if side not in (canvas.side, BOTH) and not canvas.dual_view:
            continue
        x, y = canvas.to_screen(*canvas.scene_xy(board.pad_x[pin], board.pad_y[pin], side))
        if not canvas.rect().adjusted(-16, -16, 16, 16).contains(int(x), int(y)):
            continue
        if canvas.ai_focus is not None:
            _paint_probe_target(canvas, painter, QPointF(x, y), pin, role, label)
            continue
        color = QColor("#ff8989" if role == "V" else "#85d8ff")
        painter.setPen(QPen(color, 2))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QPointF(x, y), 7, 7)
        width = painter.fontMetrics().horizontalAdvance(label) + 10
        badge = QRectF(x + 9 if role == "V" else x - width - 9, y - 10, width, 20)
        painter.setBrush(QColor("#171b21"))
        painter.drawRoundedRect(badge, 4, 4)
        painter.drawText(badge, Qt.AlignCenter, label)
    painter.restore()


def _paint_probe_target(canvas, painter, center, pin, role, label):
    bounds = canvas.rect().adjusted(8, 8, -8, -8)
    if bounds.width() < 40:
        return
    x, y = center.x(), center.y()
    title = f"{label} · Ponta {'vermelha (V/Ω)' if role == 'V' else 'preta (COM)'}"
    detail = f"Encoste aqui · pad {canvas.board.pin_label(pin)}"
    metrics = painter.fontMetrics()
    line = metrics.height() + 4
    width = min(max(metrics.horizontalAdvance(title), metrics.horizontalAdvance(detail)) + 24, bounds.width())
    height = 2 * line + 10
    if bounds.height() < height:
        return
    left = min(max(x - width / 2, bounds.left()), bounds.right() - width)
    top = y - height - 44 if y - height - 44 >= bounds.top() else y + 44
    top = min(max(top, bounds.top()), bounds.bottom() - height)
    card = QRectF(left, top, width, height)
    edge = QPointF(card.center().x(), card.bottom() if card.center().y() < y else card.top())
    color = QColor("#ff7777" if role == "V" else "#ffffff")
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(Qt.NoBrush)
    for pen in (QPen(QColor("#080a0d"), 6), QPen(color, 2.5)):
        painter.setPen(pen)
        painter.drawLine(edge, center)
        painter.drawEllipse(center, 13, 13)
        painter.drawLine(QPointF(x - 6, y), QPointF(x + 6, y))
        painter.drawLine(QPointF(x, y - 6), QPointF(x, y + 6))
    painter.setBrush(QColor("#171b21"))
    painter.drawRoundedRect(card, 6, 6)
    painter.drawText(QRectF(left + 10, top + 5, width - 20, line), Qt.AlignCenter,
                     metrics.elidedText(title, Qt.ElideRight, int(width) - 20))
    painter.drawText(QRectF(left + 10, top + line + 5, width - 20, line), Qt.AlignCenter,
                     metrics.elidedText(detail, Qt.ElideRight, int(width) - 20))


class AssistantPanel(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.settings = window.settings
        self.network = QNetworkAccessManager(self)
        self.conversations = WeakKeyDictionary()
        self.tokens = {}  # Credenciais de sessão dos outros provedores.
        self.board = self.canvas = self.reply = None

        layout = QVBoxLayout(self)
        self.provider_label = QLabel()
        self.provider_label.setTextFormat(Qt.PlainText)
        self.provider_label.setWordWrap(True)
        configure = QPushButton("Configurar provedor…")
        configure.clicked.connect(self.configure)
        layout.addWidget(self.provider_label)
        layout.addWidget(configure)
        notice = QLabel("Ao enviar, o provedor recebe a conversa e um recorte de pinos e redes da placa aberta. "
                        "O arquivo e o PDF não são enviados.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.answer = QPlainTextEdit()
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("Abra uma placa e descreva o defeito. Depois, informe as leituras com unidade.")
        layout.addWidget(self.answer, 2)
        label = QLabel("Escolha uma medição para ver a escala e localizar as duas pontas.")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.steps = QListWidget()
        self.steps.setWordWrap(True)
        layout.addWidget(self.steps, 1)
        self.measurement = QPlainTextEdit()
        self.measurement.setAccessibleName("Escala e posição das pontas da medição selecionada")
        self.measurement.setReadOnly(True)
        self.measurement.setPlaceholderText("Escala e pontas da medição selecionada")
        layout.addWidget(self.measurement, 2)
        probes = QHBoxLayout()
        self.black_button = QPushButton("Localizar ponta preta")
        self.black_button.setEnabled(False)
        self.black_button.clicked.connect(lambda: self.focus_step(self.steps.currentRow(), black=True))
        self.red_button = QPushButton("Localizar ponta vermelha")
        self.red_button.setEnabled(False)
        self.red_button.clicked.connect(lambda: self.focus_step(self.steps.currentRow()))
        probes.addWidget(self.black_button)
        probes.addWidget(self.red_button)
        layout.addLayout(probes)
        self.show_all_button = QPushButton("Mostrar todas as marcações")
        self.show_all_button.setEnabled(False)
        self.show_all_button.clicked.connect(self.clear_probe_focus)
        layout.addWidget(self.show_all_button)
        self.steps.currentRowChanged.connect(self._show_measurement)
        self.question = QLineEdit()
        self.question.setAccessibleName("Relato do defeito ou leitura do multímetro")
        self.question.setPlaceholderText("Ex.: GPU não liga. Onde testar a alimentação PCIe?")
        self.question.setMaxLength(3000)
        self.question.returnPressed.connect(self.send)
        layout.addWidget(self.question)
        buttons = QHBoxLayout()
        self.send_button = QPushButton("Enviar")
        self.send_button.clicked.connect(self.send)
        self.reset_button = QPushButton("Limpar conversa")
        self.reset_button.clicked.connect(self.reset)
        buttons.addWidget(self.send_button)
        buttons.addWidget(self.reset_button)
        layout.addLayout(buttons)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self._update_provider()
        self._refresh()

    def provider(self):
        value = self.settings.value("ia/provedor", "9Router")
        return value if value in PROVIDERS else "9Router"

    def config(self, provider):
        default, env, _ = PROVIDERS[provider]
        return (self.settings.value(f"ia/{provider}/url", os.environ.get(f"{env}_URL", default) if env else default),
                self.settings.value(f"ia/{provider}/modelo", os.environ.get(f"{env}_MODEL", "") if env else ""))

    def api_key(self, provider, endpoint):
        fallback = os.environ.get(PROVIDERS[provider][2], "")
        if provider == "9Router" and sys.platform == "linux":
            try:
                return router_key(endpoint) or fallback
            except ValueError:
                if not fallback and self.settings.value("ia/9Router/endpoint_chave") == endpoint:
                    raise
                return fallback
        return self.tokens.get(provider, fallback)

    def _update_provider(self):
        provider = self.provider()
        _, model = self.config(provider)
        self.provider_label.setText(f"{provider} · {model or 'modelo não configurado'}")

    def configure(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Provedor do assistente")
        form = QFormLayout(dialog)
        providers = QComboBox()
        providers.addItems(PROVIDERS)
        providers.setCurrentText(self.provider())
        url, token = QLineEdit(), QLineEdit()
        models = QComboBox()
        models.setEditable(True)
        models.setInsertPolicy(QComboBox.NoInsert)
        models.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        models.setMinimumContentsLength(24)
        model = models.lineEdit()
        token.setEchoMode(QLineEdit.Password)
        model.setPlaceholderText("ID exato do modelo ou combo")
        list_models = QPushButton("Listar modelos")
        list_models.setAutoDefault(False)
        model_row = QHBoxLayout()
        model_row.addWidget(models, 1)
        model_row.addWidget(list_models)
        model_label = QLabel("&Modelo")
        model_label.setBuddy(models)
        form.addRow("Provedor", providers)
        form.addRow("URL base", url)
        form.addRow(model_label, model_row)
        form.addRow("Chave API", token)
        error = QLabel()
        error.setWordWrap(True)
        form.addRow(error)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        form.addRow(buttons)

        saved_endpoint = saved_key = ""
        model_reply = None
        max_list_size = 4 * 1024 * 1024

        def clear_models():
            nonlocal model_reply
            if model_reply is not None:
                reply, model_reply = model_reply, None
                reply.abort()
            identifier = model.text()
            models.clear()
            model.setText(identifier)
            list_models.setEnabled(True)
            error.clear()

        def show_models(reply):
            nonlocal model_reply
            reply.deleteLater()
            if model_reply is not reply:
                return
            model_reply = None
            list_models.setEnabled(True)
            status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            if reply.bytesAvailable() > max_list_size:
                error.setText("Lista de modelos grande demais.")
                return
            if reply.error() != QNetworkReply.NoError or status != 200:
                error.setText(f"Falha ao listar modelos (HTTP {status}). Confira a URL e a chave API." if status
                              else "Não foi possível conectar ao provedor para listar modelos.")
                return
            try:
                rows = json.loads(bytes(reply.readAll()))["data"]
                if not isinstance(rows, list):
                    raise ValueError
                identifiers = sorted({item["id"] for item in rows if isinstance(item, dict)
                                      and isinstance(item.get("id"), str) and item["id"].strip()}, key=str.casefold)
            except (KeyError, TypeError, ValueError):
                error.setText("O provedor não retornou uma lista de modelos compatível.")
                return
            if not identifiers:
                error.setText("O provedor não informou modelos disponíveis.")
                return
            identifier = model.text()
            models.addItems(identifiers)
            models.setCurrentIndex(models.findText(identifier))
            model.setText(identifier)
            error.setText(f"Modelos disponíveis: {len(identifiers)}. Escolha na lista ou digite o ID.")
            models.showPopup()

        def fetch_models():
            nonlocal model_reply
            clear_models()
            try:
                endpoint = chat_endpoint(url.text())
                catalog = api_endpoint(url.text(), "models")
            except ValueError as exc:
                error.setText(str(exc))
                return
            key = ""
            if token.isModified():
                key = token.text().strip()
            elif endpoint == saved_endpoint:
                key = saved_key or os.environ.get(PROVIDERS[providers.currentText()][2], "")
            list_models.setEnabled(False)
            error.setText("Consultando modelos…")
            reply = self.network.get(provider_request(catalog, key))
            model_reply = reply
            reply.readyRead.connect(lambda: reply.abort() if reply.bytesAvailable() > max_list_size else None)
            reply.finished.connect(lambda: show_models(reply))

        def load(name):
            nonlocal saved_endpoint, saved_key
            clear_models()
            address, identifier = self.config(name)
            url.setText(address)
            model.setText(identifier)
            error.clear()
            saved_endpoint = saved_key = ""
            persistent = name == "9Router" and sys.platform == "linux"
            token.setPlaceholderText("Opcional · salva no chaveiro" if persistent else "Opcional · só nesta sessão")
            try:
                if address:
                    saved_endpoint = chat_endpoint(address)
                if persistent:
                    if saved_endpoint:
                        saved_key = router_key(saved_endpoint)
                else:
                    saved_key = self.api_key(name, "")
            except ValueError as exc:
                error.setText(str(exc))
            token.setText(saved_key)

        def save():
            name = providers.currentText()
            key = token.text().strip()
            try:
                endpoint = chat_endpoint(url.text())
                if not model.text().strip():
                    raise ValueError("Informe o ID de um modelo oferecido pelo provedor.")
                if name == "9Router" and sys.platform == "linux":
                    if token.isModified() and (key or (endpoint == saved_endpoint and saved_key)):
                        router_key(endpoint, key)
                        self.settings.setValue("ia/9Router/endpoint_chave", endpoint if key else "")
                else:
                    self.tokens[name] = key
            except ValueError as exc:
                error.setText(str(exc))
                return
            self.settings.setValue("ia/provedor", name)
            self.settings.setValue(f"ia/{name}/url", url.text().strip())
            self.settings.setValue(f"ia/{name}/modelo", model.text().strip())
            dialog.accept()

        providers.currentTextChanged.connect(load)
        url.textEdited.connect(clear_models)
        token.textEdited.connect(clear_models)
        list_models.clicked.connect(fetch_models)
        dialog.finished.connect(clear_models)
        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        load(providers.currentText())
        if dialog.exec():
            self._update_provider()

    def set_board(self, board, canvas):
        if self.board is board and self.canvas is canvas:
            return
        if self.board is not board:
            draft = self.question.text()
            if self.board is not None and (draft or self.board in self.conversations):
                self.conversations.setdefault(self.board, Conversation()).draft = draft
            case = self.conversations.get(board) if board is not None else None
            self.question.setText(case.draft if case else "")
        self.board, self.canvas = board, canvas
        self._refresh()

    def _refresh(self):
        self.clear_probe_focus()
        case = self.conversations.get(self.board) if self.board is not None else None
        self.answer.setPlainText(case.text if case else "")
        self.steps.clear()
        marks = {}
        if case:
            for number, step in enumerate(case.steps, 1):
                self.steps.addItem(f"{number}. {self.pin_name(step.red)} · {MODES[step.mode].split(' · ')[0]}")
                for pin, role in ((step.red, "V"), (step.black, "P")):
                    marks.setdefault((pin, role), []).append(f"{role}{number}")
        self.steps.setCurrentRow(0 if self.steps.count() else -1)
        if self.canvas is not None:
            self.canvas.ai_marks = [(pin, role, " ".join(labels)) for (pin, role), labels in marks.items()]
            self.canvas.request_frame()
        self.send_button.setEnabled(self.board is not None and self.reply is None)
        self.reset_button.setEnabled(case is not None and self.reply is None)
        self.status.setText("Consultando provedor…" if self.reply is not None else "")

    def pin_name(self, pin):
        board = self.board
        return f"{board.pin_label(pin)} ({board.nets[int(board.net[pin])]})"

    def _show_measurement(self, row):
        self.clear_probe_focus()
        self.black_button.setEnabled(row >= 0)
        self.red_button.setEnabled(row >= 0)
        if row < 0:
            self.measurement.clear()
        else:
            step = self.conversations[self.board].steps[row]
            self.measurement.setPlainText(measurement_text(self.board, step, row + 1))

    def focus_step(self, row, black=False):
        if row >= 0 and self.board is not None:
            step = self.conversations[self.board].steps[row]
            pin, role = (step.black, "P") if black else (step.red, "V")
            self.canvas.ai_focus = (pin, role, f"{role}{row + 1}")
            self.canvas._goto_pin_keep_zoom(pin)
            self.show_all_button.setEnabled(True)
            board_window = self.canvas.window()
            if board_window is not self.window():
                board_window.setWindowState(board_window.windowState() & ~Qt.WindowMinimized)
                board_window.raise_()
                board_window.activateWindow()

    def clear_probe_focus(self):
        if self.canvas is not None and self.canvas.ai_focus is not None:
            self.canvas.ai_focus = None
            self.canvas.request_frame()
        self.show_all_button.setEnabled(False)

    def reset(self):
        self.conversations.pop(self.board, None)
        self.question.clear()
        self._refresh()

    def send(self):
        question = self.question.text().strip()
        if not question or self.board is None or self.reply is not None:
            return
        board = self.board
        provider = self.provider()
        url, model = self.config(provider)
        if not model:
            self.configure()
            return
        try:
            endpoint = chat_endpoint(url)
            token = self.api_key(provider, endpoint)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        case = self.conversations.setdefault(board, Conversation())
        previous = [pin for step in case.steps for pin in (step.red, step.black)]
        if self.canvas.sel_pin is not None:
            previous.append(self.canvas.sel_pin)
        points = candidates(board, question, self.canvas.sel_part, previous)
        context = json.dumps(list(points.values()), ensure_ascii=False)
        messages = [{"role": "system", "content": SYSTEM}, *case.history,
                    {"role": "user", "content": f"Relato: {question}\nPontos reais desta placa: {context}"}]
        request = provider_request(endpoint, token)
        request.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
        payload = json.dumps({"model": model, "messages": messages, "stream": False}, ensure_ascii=False)
        case.draft = ""
        self.question.clear()
        reply = self.network.post(request, payload.encode())
        self.reply = reply
        self._refresh()
        reply.readyRead.connect(lambda: reply.abort() if reply.bytesAvailable() > 1_000_000 else None)
        reply.finished.connect(lambda: self._finish(reply, board, case, question, points))

    def _finish(self, reply, board, case, question, points):
        status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
        data = bytes(reply.read(1_000_001))
        network_error = reply.error() != QNetworkReply.NoError
        reply.deleteLater()
        self.reply = None
        error = ""
        if status != 200 or network_error:
            error = (f"Provedor respondeu HTTP {status}. Confira URL, modelo e chave API."
                     if status else "Falha de conexão com o provedor ou tempo limite atingido.")
        else:
            try:
                if len(data) > 1_000_000:
                    raise ValueError("Resposta grande demais")
                content = json.loads(data)["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise ValueError("Texto ausente")
                reports = [message["content"] for message in case.history if message["role"] == "user"]
                advice, steps, rejected = diagnosis(content, points, [*reports, question])
            except (KeyError, TypeError, IndexError, ValueError):
                error = "Resposta incompatível. Escolha um modelo de chat capaz de responder em JSON."
            else:
                case.steps = steps
                lines = [f"Você: {question}", f"Assistente: {advice}"]
                lines.extend(measurement_text(board, step, number) for number, step in enumerate(steps, 1))
                if rejected:
                    lines.append(f"{rejected} medição(ões) descartada(s): modo ou pontos sem validação.")
                block = "\n\n".join(lines)
                case.text = f"{case.text}\n\n{block}"[-24_000:].lstrip()
                case.history = (case.history + [{"role": "user", "content": question},
                                                 {"role": "assistant", "content": block[:7500]}])[-10:]
        if error:
            if self.board is board and not self.question.text():
                self.question.setText(question)
            elif not case.draft:
                case.draft = question
        self._refresh()
        self.status.setText(error)
        if self.board is board and not error:
            self.answer.verticalScrollBar().setValue(self.answer.verticalScrollBar().maximum())
