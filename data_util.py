# -*- coding: utf-8 -*-
"""Leitura de data na tela (OCR) + feriados do Brasil — passo "Data Útil".

Usado pelo automacao.py:
  1) lê a data exibida numa região da tela com o OCR NATIVO do Windows (pt-BR);
  2) descarta a data se for fim de semana OU feriado (nacional, estadual e
     municipal conforme a UF e o município informados no passo);
  3) devolve o próximo dia útil para ser digitado no lugar.

Tudo OFFLINE: OCR do Windows + pacotes `holidays` (nacionais/estaduais) e
`feriados-municipais-brasil` (municipais por código IBGE; sem base para a
cidade, valem os feriados nacionais + estaduais).
"""
import datetime
import re
import time

# UFs do Brasil (IBGE)
UFS_BR = [
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG",
    "MS", "MT", "PA", "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR",
    "RS", "SC", "SE", "SP", "TO",
]

_RE_DATA = re.compile(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})")

_cache_feriados = {}


def data_do_texto(texto):
    """Primeira data válida (d/m/A) encontrada no texto do OCR, ou None."""
    for m in _RE_DATA.finditer(texto or ""):
        dia, mes, ano = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if ano < 100:
            ano += 2000
        try:
            return datetime.date(ano, mes, dia)
        except ValueError:
            continue
    return None


def _feriados_br(uf, ano):
    """Feriados NACIONAIS + ESTADUAIS do ano (pacote holidays, offline)."""
    chave = ((uf or "").strip().upper() or "-", ano)
    if chave not in _cache_feriados:
        import holidays
        subdiv = (uf or "").strip().upper() or None
        _cache_feriados[chave] = holidays.country_holidays(
            "BR", subdiv=subdiv, years=ano)
    return _cache_feriados[chave]


def eh_dia_util(data, uf="", ibge=""):
    """True se `data` é dia útil: fim de semana + feriados do Brasil.

    - fim de semana: sábado/domingo;
    - nacionais e estaduais: pacote `holidays` com a UF do passo;
    - municipais: pacote `feriados-municipais-brasil` (base IBGE) quando a
      cidade tem dados; sem dados, valem nacional + estadual.
    """
    if data.weekday() >= 5:
        return False
    if data in _feriados_br(uf, data.year):
        return False
    if ibge:
        try:
            import feriados_municipais_br as fm
            if fm.eh_feriado(data, int(ibge)):
                return False
        except Exception:
            pass  # cidade sem base municipal: vale nacional + estadual
    return True


def proximo_dia_util(data, uf="", ibge=""):
    """Primeiro dia útil depois de `data` (limite de segurança: 400 dias)."""
    d = data + datetime.timedelta(days=1)
    for _ in range(400):
        if eh_dia_util(d, uf, ibge):
            return d
        d += datetime.timedelta(days=1)
    return d


def municipios_disponiveis():
    """[{"ibge": ..., "municipio": ..., "uf": ...}] das cidades com base."""
    try:
        import feriados_municipais_br as fm
        return list(fm.municipios_disponiveis())
    except Exception:
        return []


# ---------------------------------------------------------------------------
#  OCR nativo do Windows (pt-BR) — sem tesseract
# ---------------------------------------------------------------------------

_motor_ocr = {}


def _obter_motor():
    """Motor OCR do Windows em pt-BR (cacheia o resultado)."""
    if "motor" in _motor_ocr:
        return _motor_ocr["motor"]
    motor = None
    try:
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
        try:
            motor = OcrEngine.try_create_from_language(Language("pt-BR"))
        except Exception:
            motor = None
        if motor is None:
            try:
                motor = OcrEngine.try_create_from_user_profile_languages()
            except Exception:
                motor = None
    except Exception:
        motor = None
    _motor_ocr["motor"] = motor
    return motor


def ocr_texto(imagem):
    """Texto reconhecido numa imagem PIL pelo OCR do Windows ("" se falhar)."""
    import asyncio
    import os
    import tempfile
    motor = _obter_motor()
    if motor is None or imagem is None:
        return ""
    caminho = os.path.join(
        tempfile.gettempdir(),
        "_ocr_data_%s_%d.png" % (os.getpid(), time.time_ns()))
    try:
        imagem.save(caminho, format="PNG")

        async def _rodar():
            from winrt.windows.storage import StorageFile, FileAccessMode
            from winrt.windows.graphics.imaging import BitmapDecoder
            arquivo = await StorageFile.get_file_from_path_async(caminho)
            stream = await arquivo.open_async(FileAccessMode.READ)
            decodificador = await BitmapDecoder.create_async(stream)
            bitmap = await decodificador.get_software_bitmap_async()
            resultado = await motor.recognize_async(bitmap)
            return resultado.text or ""
        return asyncio.run(_rodar()) or ""
    except Exception:
        return ""
    finally:
        try:
            os.unlink(caminho)
        except OSError:
            pass


def ler_data_na_tela(regiao, tentativas=3, ampliar=3):
    """Lê uma data na região da tela (mss + OCR). Devolve (data|None, texto).

    Repete a leitura até `tentativas` vezes (texto pode estar aparecendo).
    """
    from PIL import Image
    import mss
    larg = int(regiao.get("largura", 0) or 0)
    alt = int(regiao.get("altura", 0) or 0)
    if larg <= 0 or alt <= 0:
        return None, ""
    rect = {"left": int(regiao.get("x", 0) or 0),
            "top": int(regiao.get("y", 0) or 0),
            "width": larg, "height": alt}
    texto = ""
    for _ in range(max(1, int(tentativas))):
        try:
            with mss.mss() as sct:
                quadro = sct.grab(rect)
            img = Image.frombytes("RGB", quadro.size, quadro.rgb)
            if ampliar and ampliar > 1:
                # texto pequeno em tela: amplia antes do OCR
                img = img.resize((img.width * ampliar, img.height * ampliar),
                                 Image.LANCZOS)
            texto = ocr_texto(img)
        except Exception:
            texto = ""
        achou = data_do_texto(texto)
        if achou:
            return achou, texto
        time.sleep(0.4)
    return None, texto
