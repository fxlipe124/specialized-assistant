"""Voz do canal Telegram do Claude Code: transcreve o áudio recebido e responde em áudio, ambos pelo VoiceStudio local.
Um arquivo só, em stdlib, no lugar dos sete scripts .sh que o guia genérico cita e nunca forneceu.
Telegram só mostra como mensagem de voz um OGG/Opus; o VoiceStudio devolve mp3, por isso o áudio passa pelo ffmpeg.
VoiceStudio em 127.0.0.1:3900 sem chave (loopback); o token do bot vem do .env do canal e nunca é impresso."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

PASTA = Path(os.environ.get("TELEGRAM_STATE_DIR") or Path.home() / ".claude" / "channels" / "telegram")
ESTADO = PASTA / "state"
VOICESTUDIO = os.environ.get("VOICESTUDIO_URL", "http://127.0.0.1:3900").rstrip("/")
IDIOMA = os.environ.get("TELEGRAM_VOZ_IDIOMA", "pt")
APP = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "VoiceStudio" / "VoiceStudio.exe"
APP_ESPERA = 6 * 60  # 17/11/2026: do clique à porta dar 200 levou ~3 min
SILENCIO_DB = -60  # pico até isso é microfone mudo; o piso digital é -91
DIGITANDO_INTERVALO = 4  # o "digitando" do Telegram some sozinho em ~5 s
PENSANDO = "pensando"  # status que vira o rascunho vazio: no Telegram Desktop, uma bolha de reticências (18/11/2026)
PLANO_EQUILIBRADO = "381b4222-f694-41f0-9685-ff5bb260df2e"  # GUID fixo do Windows
GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DIGITANDO_TETO = 15 * 60  # ponytail: teto fixo se o Stop não vier; turno mais longo que isso perde o indicador


def chave(nome: str) -> str:
    if os.environ.get(nome):
        return os.environ[nome]
    try:
        for linha in (PASTA / ".env").read_text(encoding="utf-8").splitlines():
            if linha.startswith(nome + "="):
                return linha.split("=", 1)[1].strip()
    except FileNotFoundError:
        pass
    sys.exit(f"{nome} ausente em {PASTA / '.env'}")


def multipart(campos: dict, arquivos: dict) -> tuple[bytes, str]:
    fronteira = uuid.uuid4().hex
    partes = []
    for nome, valor in campos.items():
        partes.append(f'--{fronteira}\r\nContent-Disposition: form-data; name="{nome}"\r\n\r\n{valor}\r\n'.encode())
    for nome, (arquivo, conteudo, tipo) in arquivos.items():
        cabecalho = f'--{fronteira}\r\nContent-Disposition: form-data; name="{nome}"; filename="{arquivo}"\r\nContent-Type: {tipo}\r\n\r\n'
        partes.append(cabecalho.encode() + conteudo + b"\r\n")
    partes.append(f"--{fronteira}--\r\n".encode())
    return b"".join(partes), f"multipart/form-data; boundary={fronteira}"


def requisitar(url: str, cabecalhos: dict, corpo: bytes | None = None) -> bytes:
    pedido = urllib.request.Request(url, data=corpo, headers=cabecalhos, method="POST" if corpo is not None else "GET")
    try:
        with urllib.request.urlopen(pedido, timeout=300) as resposta:
            return resposta.read()
    except urllib.error.HTTPError as erro:
        # A URL do Telegram leva o token: só o host e o corpo do erro saem.
        sys.exit(f"HTTP {erro.code} em {urllib.parse.urlsplit(url).netloc}: {erro.read().decode('utf-8', 'replace')[:800]}")
    except urllib.error.URLError as erro:  # rede fora (ENOTFOUND, recusa) saía como traceback; vem depois do HTTPError, que é subclasse
        sys.exit(f"sem conexão com {urllib.parse.urlsplit(url).netloc}: {erro.reason}")


def voicestudio_no_ar() -> bool:
    try:
        with urllib.request.urlopen(f"{VOICESTUDIO}/health", timeout=5) as resposta:
            return resposta.status == 200
    except OSError:  # recusa (app fechado) e 503 "[starting]" (motor subindo) contam como fora
        return False


def garantir_voicestudio() -> None:
    """Com o app fechado a primeira chamada sempre falhava (porta recusada): abre o app e espera o motor."""
    if voicestudio_no_ar():
        return
    lista = subprocess.run(["tasklist", "/FI", "IMAGENAME eq VoiceStudio.exe", "/NH"], capture_output=True, text=True, errors="replace")
    if "VoiceStudio.exe" not in lista.stdout:
        # Pelo explorer o app nasce fora da árvore desta sessão; filho dela, o taskkill /T do reinício o mataria junto.
        subprocess.Popen(["explorer.exe", str(APP)])
        print("VoiceStudio estava fechado: abri e estou esperando o motor subir (~3 min)", file=sys.stderr, flush=True)
    fim = time.time() + APP_ESPERA
    while time.time() < fim:
        time.sleep(5)
        if voicestudio_no_ar():
            return
    sys.exit(f"VoiceStudio não respondeu em {APP_ESPERA // 60} min em {VOICESTUDIO}/health")


def ler_estado(nome: str, padrao: str) -> str:
    arquivo = ESTADO / nome
    return arquivo.read_text(encoding="utf-8").strip() if arquivo.exists() else padrao


def gravar_estado(nome: str, valor: str) -> None:
    ESTADO.mkdir(parents=True, exist_ok=True)
    (ESTADO / nome).write_text(valor, encoding="utf-8")


def modo(chat_id: str, novo: str | None = None) -> str:
    if novo:
        if novo not in ("texto", "audio"):
            sys.exit("modo é 'texto' ou 'audio'")
        gravar_estado(f"{chat_id}.modo", novo)
    return ler_estado(f"{chat_id}.modo", "texto")


def pico_db(saida_ffmpeg: str) -> float | None:
    m = re.search(r"max_volume: (\S+) dB", saida_ffmpeg)
    return float(m.group(1)) if m else None  # float() aceita o "-inf" do silêncio absoluto


def transcrever(caminho: str) -> str:
    # 17/11/2026: três áudios mudos (-91 dB do começo ao fim) viraram transcrição vazia e um "repete?" sem causa.
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", caminho, "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    pico = pico_db(r.stderr)
    if pico is not None and pico <= SILENCIO_DB:
        sys.exit(f"áudio mudo: pico de {pico:.0f} dB, nada foi captado. Confira o microfone do Telegram no celular e grave de novo.")
    conteudo = Path(caminho).read_bytes()
    garantir_voicestudio()
    corpo, tipo = multipart({"language": IDIOMA}, {"file": (Path(caminho).name, conteudo, "application/octet-stream")})
    resposta = requisitar(f"{VOICESTUDIO}/v1/audio/transcriptions", {"Content-Type": tipo}, corpo)
    return json.loads(resposta)["text"].strip()


def sintetizar(texto: str, destino: Path) -> None:
    voz = json.loads(ler_estado("voz.json", "{}"))
    pedido = {"input": texto, "language": IDIOMA, "response_format": "mp3", "voice": voz.get("voice", "default")}
    if voz.get("model"):
        pedido["model"] = voz["model"]
    garantir_voicestudio()
    mp3 = requisitar(f"{VOICESTUDIO}/v1/audio/speech", {"Content-Type": "application/json"}, json.dumps(pedido).encode())
    with tempfile.TemporaryDirectory() as pasta:
        entrada = Path(pasta) / "voz.mp3"
        entrada.write_bytes(mp3)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(entrada), "-c:a", "libopus", "-b:a", "48k", str(destino)], check=True)


def telegram(metodo: str, corpo: bytes, tipo: str = "application/json") -> dict | bool:
    url = f"https://api.telegram.org/bot{chave('TELEGRAM_BOT_TOKEN')}/{metodo}"
    resultado = json.loads(requisitar(url, {"Content-Type": tipo}, corpo))
    if not resultado.get("ok"):
        sys.exit(f"Telegram recusou: {resultado.get('description')}")
    return resultado["result"]


def mandar(chat_id: str, texto: str, markdown: bool = False) -> None:
    # Em MarkdownV2 o teto de 4096 vale depois do parse; cortar o texto escapado partiria uma entidade.
    pedido = {"chat_id": chat_id, "text": texto, "parse_mode": "MarkdownV2"} if markdown else {"chat_id": chat_id, "text": texto[:4096]}
    telegram("sendMessage", json.dumps(pedido).encode())


def escapar(texto: str) -> str:
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", texto)


def recolhido(texto: str) -> str:
    # Bloco recolhível do MarkdownV2: o Telegram mostra 3 linhas e abre o resto no toque (testado em 18/11/2026).
    return "**" + "\n".join(">" + escapar(linha) for linha in texto.split("\n")) + "||"


def falar(chat_id: str, texto: str, responder_a: str | None = None) -> None:
    # O laço do "digitando" lê a ação a cada envio: durante a síntese o chat mostra "gravando áudio".
    gravar_estado("digitando_acao", "record_voice")
    try:
        try:
            telegram("sendChatAction", json.dumps({"chat_id": chat_id, "action": "record_voice"}).encode())
        except (SystemExit, OSError):
            pass  # sem o indicador o áudio ainda sai
        with tempfile.TemporaryDirectory() as pasta:
            ogg = Path(pasta) / "voz.ogg"
            sintetizar(texto, ogg)
            campos = {"chat_id": chat_id}
            if responder_a:
                campos["reply_parameters"] = json.dumps({"message_id": int(responder_a)})
            corpo, tipo = multipart(campos, {"voice": ("voz.ogg", ogg.read_bytes(), "audio/ogg")})
        telegram("sendVoice", corpo, tipo)
    finally:
        gravar_estado("digitando_acao", "typing")


def chat_do_hook(evento: dict) -> str | None:
    # O plugin 0.0.7 marca source="plugin:telegram:telegram"; o padrão antigo, só "telegram", nunca casava.
    achado = re.search(r'<channel source="[^"]*telegram"[^>]*\bchat_id="(-?\d+)"', evento.get("prompt", ""))
    if achado:
        gravar_estado("ultimo_chat", achado.group(1))
        return achado.group(1)
    if ultimo := ler_estado("ultimo_chat", ""):
        return ultimo
    permitidos = json.loads((PASTA / "access.json").read_text(encoding="utf-8")).get("allowFrom", [])
    return str(permitidos[0]) if len(permitidos) == 1 else None


def andamento(evento: dict) -> str:
    """Linha do rascunho ao vivo para a ferramenta que vai rodar; "" esconde o rascunho, PENSANDO mostra a bolha vazia."""
    nome, entrada = evento.get("tool_name", ""), evento.get("tool_input") or {}
    if not nome:
        return PENSANDO  # UserPromptSubmit: ainda nenhuma ferramenta
    if "telegram" in nome:
        return ""  # reply e cia.: a mensagem apaga o rascunho, e o laço não pode trazê-lo de volta logo depois
    arquivo = Path(entrada.get("file_path") or entrada.get("notebook_path") or "").name
    linha = {"Bash": entrada.get("description") or "Rodando um comando",
             "Read": f"Lendo {arquivo}", "Edit": f"Editando {arquivo}", "Write": f"Escrevendo {arquivo}",
             "NotebookEdit": f"Editando {arquivo}", "Grep": f"Procurando \"{entrada.get('pattern', '')[:40]}\"",
             "Glob": "Procurando arquivos", "WebFetch": f"Lendo {urllib.parse.urlsplit(entrada.get('url', '')).netloc}",
             "WebSearch": f"Pesquisando \"{entrada.get('query', '')[:40]}\"",
             "Agent": entrada.get("description") or "Delegando a um subagente"}.get(nome, nome.split("__")[-1])
    return linha[:200]  # o Bash leva a descrição que a sessão escreve, nunca o comando; as reticências o Telegram anima


def destacado(*argumentos: str) -> None:
    sem_janela = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    # Saídas em DEVNULL: herdando o stdout do hook, o Claude Code esperaria o processo terminar.
    subprocess.Popen([sys.executable, "-I", __file__, *argumentos], creationflags=sem_janela,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


def mensagens_do_prompt(prompt: str) -> set[str]:
    achadas = set()
    for tag in re.findall(r'<channel source="[^"]*telegram"[^>]*>', prompt):
        chat, mensagem = re.search(r'\bchat_id="(-?\d+)"', tag), re.search(r'\bmessage_id="(\d+)"', tag)
        if chat and mensagem:
            achadas.add(f"{chat.group(1)}:{mensagem.group(1)}")
    return achadas


def anotar_reacoes(evento: dict) -> None:
    """O 👀 do plugin (ackReaction) nunca saía; aqui se anota cada mensagem recebida para o Stop tirar a reação."""
    pendentes = set(filter(None, ler_estado("reacoes", "").split()))
    pendentes |= mensagens_do_prompt(evento.get("prompt", ""))
    entrada = evento.get("tool_input") or {}
    if evento.get("tool_name", "").endswith("__react"):
        pendentes.discard(f"{entrada.get('chat_id')}:{entrada.get('message_id')}")  # a reação que a sessão pôs fica
    gravar_estado("reacoes", "\n".join(sorted(pendentes)))


def limpar_reacoes() -> None:
    pendentes = set(filter(None, ler_estado("reacoes", "").split()))
    gravar_estado("reacoes", "")
    for item in pendentes:
        chat, mensagem = item.split(":")
        try:
            telegram("setMessageReaction", json.dumps({"chat_id": int(chat), "message_id": int(mensagem), "reaction": []}).encode())
        except (SystemExit, OSError):
            pass  # mensagem apagada ou rede fora: o 👀 fica, nada mais quebra


def digitando(evento: dict) -> None:
    anotar_reacoes(evento)
    gravar_estado("digitando_status", andamento(evento))
    marca = ESTADO / "digitando"
    if marca.exists() and marca.read_text(encoding="utf-8") and time.time() - marca.stat().st_mtime < 3 * DIGITANDO_INTERVALO:
        return  # laço vivo: ele regrava a marca a cada envio
    chat = chat_do_hook(evento)
    if not chat:
        return
    ficha = uuid.uuid4().hex
    gravar_estado("digitando", ficha)
    destacado("digitando-laco", chat, ficha)


def digitando_laco(chat: str, ficha: str) -> None:
    fim = time.time() + DIGITANDO_TETO
    rascunho = int(ficha[:7], 16) + 1  # o mesmo id no turno inteiro: o Telegram anima a troca de texto em vez de piscar
    while time.time() < fim and ler_estado("digitando", "") == ficha:
        try:
            acao = ler_estado("digitando_acao", "typing")
            telegram("sendChatAction", json.dumps({"chat_id": chat, "action": acao}).encode())
            if status := ler_estado("digitando_status", ""):
                # O rascunho vive 30 s e some quando o bot manda mensagem; reenviado a cada 4 s, dura o turno.
                texto = "" if status == PENSANDO else status
                telegram("sendMessageDraft", json.dumps({"chat_id": int(chat), "draft_id": rascunho, "text": texto}).encode())
        except (SystemExit, OSError):
            pass  # falha de rede num envio não derruba o indicador
        if ler_estado("digitando", "") != ficha:
            return  # o Stop chegou durante o envio: não ressuscitar a marca
        gravar_estado("digitando", ficha)
        time.sleep(DIGITANDO_INTERVALO)


def sessao_telegram() -> list[dict]:
    r = subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return [a for a in json.loads(r.stdout or "[]") if a.get("name") == "telegram" and a.get("kind") == "interactive"]


def reiniciar_agora() -> None:
    chat = chat_do_hook({})
    sessoes = sessao_telegram()
    if len(sessoes) != 1:
        return mandar(chat, f"Não zerei: achei {len(sessoes)} sessões com o nome telegram.")
    # Espera o turno que pediu o reinício acabar, para a resposta dele (texto e áudio) sair antes.
    for _ in range(90):
        time.sleep(2)
        atual = sessao_telegram()
        if not atual or atual[0].get("status") == "idle":
            break
    else:
        return mandar(chat, "Não zerei: a sessão continuou ocupada por 3 minutos.")
    bot = PASTA / "bot.pid"
    antes = bot.stat().st_mtime if bot.exists() else 0
    subprocess.run(["taskkill", "/PID", str(sessoes[0]["pid"]), "/T", "/F"], capture_output=True)
    gravar_estado("digitando", "")
    subprocess.Popen(["explorer.exe", str(PASTA / "iniciar.cmd")])
    for _ in range(60):
        time.sleep(2)
        if bot.exists() and bot.stat().st_mtime > antes:
            return mandar(chat, "Voltei, com a conversa zerada.")
    mandar(chat, "Reabri a sessão, mas o bot não subiu em 2 minutos. Confira no PC.")


def processo_vivo(pid: str) -> bool:
    lista = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, errors="replace")
    return f" {pid} " in lista.stdout


def saude() -> None:
    # Só lê: o VoiceStudio fechado continua fechado (abre no próximo áudio) e nenhuma sessão é tocada.
    bot = PASTA / "bot.pid"
    pid = bot.read_text(encoding="utf-8").strip() if bot.exists() else ""
    linhas = ["Bot: " + ("no ar" if pid and processo_vivo(pid) else "fora") + (f" (pid {pid})" if pid else "")]
    linhas.append("VoiceStudio: " + ("no ar" if voicestudio_no_ar() else "fechado; abre sozinho no próximo áudio"))
    r = subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    agentes = json.loads(r.stdout or "[]")
    telegram_abertas = sum(a.get("name") == "telegram" and a.get("kind") == "interactive" for a in agentes)
    linhas.append(f"Sessões do Telegram: {telegram_abertas}" + ("" if telegram_abertas == 1 else " (o normal é 1; o /zerar recusa)"))
    fundo = [a for a in agentes if a.get("kind") == "background"]
    linhas.append(f"Em segundo plano: {len(fundo)}")
    linhas += [f"  {a['id']} {a.get('state', '?')}{' (esperando você)' if a.get('state') == 'blocked' else ''} · {a.get('name', '')}"
               for a in fundo]
    print("\n".join(linhas))


MENU = [{"command": "zerar", "description": "Zera esta conversa e volta em cerca de um minuto"},
        {"command": "sessoes", "description": "Lista as sessões em segundo plano"},
        {"command": "saude", "description": "Bot, VoiceStudio e sessões esperando você"}]


def menu() -> None:
    # O plugin regrava o menu dele (start/help/status) para todos os chats privados a cada subida;
    # no escopo de um chat só, que o Telegram prioriza, o nosso sobrevive. A ação de cada um está em instrucoes-voz.md.
    chat = chat_do_hook({})
    if not chat:
        sys.exit("sem chat conhecido: mande uma mensagem ao bot ou deixe um só usuário no allowFrom do access.json")
    telegram("setMyCommands", json.dumps({"commands": MENU, "scope": {"type": "chat", "chat_id": int(chat)}}).encode())
    print(f"menu registrado no chat {chat}: " + " ".join("/" + c["command"] for c in MENU))


def teclado(opcoes: list[str]) -> dict:
    # O toque num botão de teclado de resposta chega ao plugin como texto comum; botão inline cairia no handler dele,
    # que só trata os de permissão. A primeira opção é a recomendada e sai azul.
    botoes = [{"text": o, "style": "primary"} if i == 0 else {"text": o} for i, o in enumerate(opcoes)]
    return {"keyboard": [botoes], "one_time_keyboard": True, "resize_keyboard": True,
            "input_field_placeholder": "Toque numa opção ou escreva"}


def perguntar(chat_id: str, pergunta: str, opcoes: list[str]) -> None:
    telegram("sendMessage", json.dumps({"chat_id": chat_id, "text": pergunta, "reply_markup": teclado(opcoes)}).encode())
    gravar_estado("digitando_status", "")  # 30/11/2026: sem isso o rascunho com a descrição do Bash ficava sob a pergunta


def pedido_rico(chat_id: str, markdown: str, responder_a: str | None = None) -> dict:
    # Mensagem rica (Bot API 10.4): tabela, título, task list e <details> em markdown comum, sem escape, até 32768 caracteres.
    pedido = {"chat_id": int(chat_id), "rich_message": {"markdown": markdown}}
    if responder_a:
        pedido["reply_parameters"] = {"message_id": int(responder_a), "allow_sending_without_reply": True}
    return pedido


def responder(chat_id: str, markdown: str, responder_a: str | None = None) -> None:
    mensagem = telegram("sendRichMessage", json.dumps(pedido_rico(chat_id, markdown, responder_a)).encode())
    gravar_estado("digitando_status", "")  # sem isso o laço do "digitando" traz o rascunho de volta em até 4 s
    print(f"message_id {mensagem['message_id']}")


PERFIL = {"setMyShortDescription": {"short_description": "Claude Code no seu computador, por texto e áudio."},
          "setMyDescription": {"description": "Converse com o Claude Code que roda no seu computador, por texto ou áudio: "
                               "ele lê e edita arquivos, roda comandos e abre sessões em segundo plano. "
                               "Só atende quem está na lista de acesso do dono."}}


def perfil() -> None:
    for metodo, corpo in PERFIL.items():
        telegram(metodo, json.dumps(corpo).encode())
    print("perfil gravado: descrição curta e descrição do chat vazio")


def vozes() -> None:
    garantir_voicestudio()
    dados = json.loads(requisitar(f"{VOICESTUDIO}/v1/audio/voices", {}))
    for voz in dados.get("voices", []) if isinstance(dados, dict) else dados:
        print(f"{voz.get('voice_id')}  {voz.get('name')}  {voz.get('type', '')}  {voz.get('language') or ''}".rstrip())


def demo() -> None:
    global ESTADO
    corpo, tipo = multipart({"chat_id": "1"}, {"voice": ("v.ogg", b"\x00\x01", "audio/ogg")})
    fronteira = tipo.split("boundary=")[1]
    assert corpo.startswith(f"--{fronteira}\r\n".encode()) and corpo.endswith(f"--{fronteira}--\r\n".encode())
    assert b'name="voice"; filename="v.ogg"' in corpo and b"\x00\x01\r\n" in corpo
    assert pico_db("[Parsed_volumedetect_0 @ 0x1] max_volume: -91.0 dB\n") == -91.0
    assert pico_db("max_volume: -inf dB") == float("-inf") and pico_db("Invalid data found") is None
    assert escapar("a.b (c) 1-2 x_y \\") == "a\\.b \\(c\\) 1\\-2 x\\_y \\\\"
    assert recolhido("um.\n\ndois") == "**>um\\.\n>\n>dois||"
    assert andamento({"prompt": "oi"}) == PENSANDO
    assert andamento({"tool_name": "Bash", "tool_input": {"command": "rm x", "description": "Roda os testes"}}) == "Roda os testes"
    assert andamento({"tool_name": "Read", "tool_input": {"file_path": "C:/a/b/telegram_voz.py"}}) == "Lendo telegram_voz.py"
    assert andamento({"tool_name": "mcp__plugin_telegram_telegram__reply", "tool_input": {}}) == ""
    assert andamento({"tool_name": "mcp__x__busca", "tool_input": {}}) == "busca"
    assert [b.get("style") for b in teclado(["Sobe", "Ainda não"])["keyboard"][0]] == ["primary", None]
    assert pedido_rico("42", "# oi") == {"chat_id": 42, "rich_message": {"markdown": "# oi"}}
    assert pedido_rico("42", "x", "7")["reply_parameters"] == {"message_id": 7, "allow_sending_without_reply": True}
    assert all(len(c) <= limite for c, limite in ((PERFIL["setMyShortDescription"]["short_description"], 120),
                                                  (PERFIL["setMyDescription"]["description"], 512)))
    with tempfile.TemporaryDirectory() as pasta:
        ESTADO = Path(pasta)
        assert modo("42") == "texto"
        assert modo("42", "audio") == "audio" and modo("42") == "audio"
        assert chat_do_hook({"prompt": '<channel source="telegram" chat_id="123" message_id="9">oi'}) == "123"
        assert chat_do_hook({"tool_name": "Bash"}) == "123"  # PreToolUse não traz o prompt: usa o último chat
        anotar_reacoes({"prompt": '<channel source="plugin:telegram:telegram" chat_id="5" message_id="8" user="f">a</channel>'
                                  '<channel source="plugin:telegram:telegram" chat_id="5" message_id="9" user="f">b</channel>'})
        anotar_reacoes({"tool_name": "Bash", "tool_input": {}})
        assert set(ler_estado("reacoes", "").split()) == {"5:8", "5:9"}
        anotar_reacoes({"tool_name": "mcp__plugin_telegram_telegram__react", "tool_input": {"chat_id": "5", "message_id": "9"}})
        assert ler_estado("reacoes", "").split() == ["5:8"]
    print("ok")


USO = """uso: telegram_voz.py <comando>
  modo <chat_id> [texto|audio]       lê ou troca o modo de resposta do chat
  transcrever <arquivo>              imprime o texto do áudio
  falar <chat_id> [reply_to]         lê o texto do stdin e manda como mensagem de voz
  amostra <arquivo.ogg>              lê o texto do stdin e grava o áudio, sem Telegram
  vozes                              lista as vozes do VoiceStudio
  voz <voice_id> [modelo]            escolhe a voz (padrão: 'default' no motor ativo)
  digitando [parar]                  hook: mantém o "digitando" do Telegram ligado enquanto a sessão trabalha; o parar tira o 👀
  reiniciar                          zera a sessão do Telegram depois do turno atual e avisa quando voltar
  acordado <comando>...              roda o comando no plano "Sem suspensão" e devolve o plano anterior quando ele sai
  saude                              bot, VoiceStudio e sessões, sem mexer em nada
  responder <chat_id> [reply_to]     lê markdown do stdin e manda como mensagem rica (tabela, <details>, sem escape)
  perguntar <chat_id> <opção>...     lê a pergunta do stdin e manda com um botão por opção (a primeira sai azul)
  perfil                             grava a descrição do bot (uma vez basta)
  menu                               registra /zerar, /sessoes e /saude no menu do bot (uma vez basta)
  --demo                             auto-check, sem rede"""


def powercfg(*argumentos: str) -> str:
    return subprocess.run(["powercfg", *argumentos], capture_output=True, text=True, errors="replace").stdout


def plano_sem_suspensao() -> str:
    """Cópia do Equilibrado que nunca suspende, nunca hiberna e ignora a tampa; criada no primeiro uso, o GUID fica no estado."""
    guid = ler_estado("plano_sem_suspensao", "")
    if guid and guid in powercfg("/list"):
        return guid
    guid = GUID.search(powercfg("/duplicatescheme", PLANO_EQUILIBRADO)).group(0)
    powercfg("/changename", guid, "Sem suspensão", "Plano da sessão do Telegram: nunca suspende, nunca hiberna, ignora a tampa")
    for modo in ("/setacvalueindex", "/setdcvalueindex"):
        for grupo, ajuste in (("SUB_SLEEP", "STANDBYIDLE"), ("SUB_SLEEP", "HIBERNATEIDLE"), ("SUB_BUTTONS", "LIDACTION")):
            powercfg(modo, guid, grupo, ajuste, "0")
    gravar_estado("plano_sem_suspensao", guid)
    return guid


def acordado(comando: list[str]) -> int:
    import ctypes
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # o Ctrl+C é do claude; sem isso o wrapper morreria e levaria a sessão junto
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED; o Windows solta quando o processo sai
    alvo = plano_sem_suspensao()
    anterior = GUID.search(powercfg("/getactivescheme")).group(0)
    if anterior == alvo:  # a sessão anterior caiu sem devolver: vale o que ela guardou
        anterior = ler_estado("plano_anterior", PLANO_EQUILIBRADO)
    gravar_estado("plano_anterior", anterior)
    powercfg("/setactive", alvo)
    vigia = subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), str(Path(__file__).with_name("temperatura_watcher.py"))],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def devolver(evento: int = 2) -> bool:
        if evento >= 2:  # 2 fechar a janela, 5 logoff, 6 desligar; o Ctrl+C (0) segue para o claude
            powercfg("/setactive", anterior)
            vigia.kill()
        return False

    # ponytail: no /zerar, se a sessão nova subir antes desta devolver o plano, ela roda no plano anterior até o próximo início
    ao_fechar = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)(devolver)  # fechar no X mata o processo sem passar pelo finally
    ctypes.windll.kernel32.SetConsoleCtrlHandler(ao_fechar, True)
    try:
        return subprocess.run(comando).returncode
    finally:
        devolver()


def main(argumentos: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # rodando com -I o PYTHONUTF8 é ignorado e o "já" sairia como cp1252
    sys.stderr.reconfigure(encoding="utf-8")  # o sys.exit(msg) sai por aqui: "áudio mudo" chegava "�udio"
    if not argumentos:
        sys.exit(USO)
    comando, resto = argumentos[0], argumentos[1:]
    if comando == "--demo":
        demo()
    elif comando == "modo" and resto:
        print(modo(*resto[:2]))
    elif comando == "transcrever" and len(resto) == 1:
        print(transcrever(resto[0]))
    elif comando == "falar" and resto:
        falar(resto[0], sys.stdin.buffer.read().decode("utf-8").strip(), resto[1] if len(resto) > 1 else None)
    elif comando == "amostra" and len(resto) == 1:
        sintetizar(sys.stdin.buffer.read().decode("utf-8").strip(), Path(resto[0]))
    elif comando == "digitando":  # hook: UserPromptSubmit e PreToolUse ligam, Stop desliga
        if resto == ["parar"]:
            gravar_estado("digitando", "")
            gravar_estado("digitando_status", "")
            destacado("limpar-reacoes")  # fora do hook: com a rede lenta, o Stop não segura a sessão
        else:
            digitando(json.loads(sys.stdin.buffer.read() or b"{}"))
    elif comando == "limpar-reacoes":
        limpar_reacoes()
    elif comando == "digitando-laco" and len(resto) == 2:
        digitando_laco(*resto)
    elif comando == "reiniciar":
        # Pelo explorer o reinício nasce fora da árvore desta sessão; filho dela, o taskkill /T o mataria junto.
        subprocess.Popen(["explorer.exe", str(PASTA / "reiniciar.cmd")])
        print("reinício agendado: a sessão fecha quando este turno terminar e volta sozinha")
    elif comando == "acordado" and resto:
        sys.exit(acordado(resto))
    elif comando == "reiniciar-agora":
        reiniciar_agora()
    elif comando == "saude":
        saude()
    elif comando == "responder" and len(resto) in (1, 2):
        responder(resto[0], sys.stdin.buffer.read().decode("utf-8").strip(), resto[1] if len(resto) == 2 else None)
    elif comando == "perguntar" and len(resto) >= 2:
        perguntar(resto[0], sys.stdin.buffer.read().decode("utf-8").strip(), resto[1:])
    elif comando == "perfil":
        perfil()
    elif comando == "menu":
        menu()
    elif comando == "vozes":
        vozes()
    elif comando == "voz" and resto:
        gravar_estado("voz.json", json.dumps({"voice": resto[0], "model": resto[1] if len(resto) > 1 else None}))
    else:
        sys.exit(USO)


if __name__ == "__main__":
    main(sys.argv[1:])
