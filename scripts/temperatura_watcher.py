"""O acordado o sobe e o derruba junto com a sessão; avulso: pyw -3 temperatura_watcher.py [chat_id], sem ele o chat do telegram_voz. Alerta no Telegram quando CPU ou GPU passam do limite; precisa do pywin32 e do nvidia-smi."""

import subprocess
import sys
import time
from pathlib import Path

# Sempre no arquivo: o pyw não tem stdout, e o DEVNULL que o acordado passa responde isatty() True no Windows.
sys.stdout = sys.stderr = open(Path(__file__).with_suffix(".log"), "a", encoding="utf-8", buffering=1)

import win32com.client

from telegram_voz import chat_do_hook, mandar

CHAT = sys.argv[1] if len(sys.argv) > 1 else chat_do_hook({})
if not CHAT:
    sys.exit("sem chat conhecido: passe o chat_id, mande uma mensagem ao bot ou deixe um só usuário no allowFrom do access.json")
LIMITE_CPU, LIMITE_GPU = 90, 85
INTERVALO, PAUSA_ALERTA = 30, 600


def cpu() -> float:
    zonas = win32com.client.GetObject("winmgmts://./root/cimv2").ExecQuery("select HighPrecisionTemperature from Win32_PerfFormattedData_Counters_ThermalZoneInformation")
    return max(z.HighPrecisionTemperature / 10 - 273.15 for z in zonas)


def gpu() -> float:
    saida = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW).stdout  # sob o pyw, sem a flag uma janela pisca a cada leitura
    return float(saida.split()[0])


def leitura() -> tuple[float, float]:
    return round(cpu(), 1), round(gpu(), 1)


def enviar(texto: str) -> None:
    try:
        mandar(CHAT, texto)
    except BaseException as erro:
        print("falha no envio:", erro, flush=True)


def main() -> None:
    c, g = leitura()
    enviar(f"Watcher de temperatura ligado. Agora: CPU {c} °C, GPU {g} °C. Alerta quando a CPU passar de {LIMITE_CPU} °C ou a GPU de {LIMITE_GPU} °C em duas leituras seguidas, no máximo um a cada 10 min.")
    ultimo = 0.0
    seguidas = 0
    while True:
        time.sleep(INTERVALO)
        try:
            c, g = leitura()
        except Exception as erro:
            print("falha na leitura:", erro, flush=True)
            continue
        print(time.strftime("%H:%M:%S"), c, g, flush=True)
        seguidas = seguidas + 1 if c > LIMITE_CPU or g > LIMITE_GPU else 0  # 30/11/2026: a TZ01 pula de 62 a 97 °C e volta em 4 s com a CPU a 21%
        if seguidas >= 2 and time.time() - ultimo > PAUSA_ALERTA:
            enviar(f"🔥 Notebook quente: CPU {c} °C (limite {LIMITE_CPU}), GPU {g} °C (limite {LIMITE_GPU}).")
            ultimo = time.time()


if __name__ == "__main__":
    main()
