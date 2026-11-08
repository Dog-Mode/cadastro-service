"""Operator-selected external documents. Request/model content cannot grant network access."""

import asyncio
import hashlib
import ipaddress
import json
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from cadastro.dominio.especificacao import Fonte


class TextoHtml(HTMLParser):
    """Keep visible text lines, including table rows, and discard executable content."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript'):
            self.hidden += 1
        if tag in ('tr', 'p', 'div', 'br', 'li'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript'):
            self.hidden = max(0, self.hidden - 1)
        if tag in ('tr', 'p', 'div', 'li'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data + ' ')


@dataclass(frozen=True)
class Documento:
    id: str
    texto: str
    fonte: Fonte
    atributos: tuple[str, ...]
    aliases: dict[str, list[str]]


class FontesExternas:
    """Fetch bounded HTTPS text/HTML from allowlisted, explicitly configured catalog pages."""

    def __init__(self, path: str, allowlist: frozenset[str] | None, max_bytes: int = 500000,
                 transport=None, resolver=None):
        self.config = json.loads(Path(path).read_text(encoding='utf-8')) if path else {'fontes': []}
        sources = self.config.get('fontes', [])
        if not isinstance(sources, list) or len(sources) > 50:
            raise ValueError('Source policy must contain at most 50 explicit sources')
        ids = [s['id'] for s in sources]
        if len(ids) != len(set(ids)):
            raise ValueError('Source IDs must be unique')
        for source in sources:
            if not all(source.get(key) for key in ('id', 'id_pdm', 'tipo', 'url', 'atributos', 'versao_data')):
                raise ValueError('Source policy is missing applicability metadata')
            if not isinstance(source['atributos'], list) or not isinstance(source.get('aliases', {}), dict):
                raise ValueError('Invalid source attribute policy')
        self.allowlist = allowlist or frozenset()
        self.max_bytes, self.transport = max_bytes, transport
        self.resolver = resolver or socket.getaddrinfo

    def disponiveis(self, req, real: bool) -> list[dict]:
        """Standards are explicit reference mappings; catalogs require verified real provenance."""
        available = []
        for source in self.config.get('fontes', []):
            if source['id_pdm'] != req.id_pdm or source['tipo'] not in ('CATALOGO_FABRICANTE', 'NORMA', 'CA_MTE'):
                continue
            if source['tipo'] != 'NORMA' and not real:
                continue
            if source['tipo'] == 'NORMA':
                if req.referencia_fabricante not in source.get('referencias', []):
                    continue
            elif (source.get('fabricante', '').strip().upper() != (req.fabricante or '').strip().upper()):
                continue
            if not set(source['atributos']) & set(req.atributos_faltantes):
                continue
            if source['tipo'] == 'NORMA' and any('RESISTENCIA' in a.upper() for a in source['atributos']):
                # Geometry standards never establish fastener strength class.
                continue
            available.append(source)
        return available

    async def ler(self, source: dict, reference: str) -> Documento:
        """Never follow redirects, use proxy environment or send model-generated URLs."""
        url = source['url'].replace('{referencia}', quote(reference, safe=''))
        parsed = urlsplit(url)
        domain = parsed.hostname or ''
        if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.fragment or not any(domain == d or domain.endswith('.' + d) for d in self.allowlist)):
            raise ValueError('Source URL rejected')
        addresses = await asyncio.to_thread(self.resolver, domain, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise ValueError('Private source address rejected')
        # Pin the checked IP while keeping certificate verification/SNI against the original host.
        # A second DNS resolution by the HTTP pool must not allow DNS rebinding to a private address.
        checked_ip = addresses[0][4][0]
        destination = httpx.URL(url).copy_with(host=checked_ip)
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False,
                                     transport=self.transport) as client:
            async with client.stream('GET', destination,
                headers={'Accept': 'text/html,text/plain', 'Host': domain},
                extensions={'sni_hostname': domain}) as response:
                response.raise_for_status()
                content_type = response.headers.get('content-type', '').split(';')[0].lower()
                if content_type not in ('text/html', 'text/plain'):
                    raise ValueError('Unsupported source format; supply a text/HTML technical sheet')
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > self.max_bytes:
                        raise ValueError('Source too large')
        raw = bytes(data).decode('utf-8', errors='strict')
        if content_type == 'text/html':
            parser = TextoHtml()
            parser.feed(raw)
            raw = ''.join(parser.parts)
        text = '\n'.join(' '.join(line.split()) for line in raw.splitlines() if line.strip())
        # A bounded extract of complete product rows, never a silently truncated technical sheet.
        lines = [line for line in text.splitlines() if reference.casefold() in line.casefold()]
        text = '\n'.join(lines)
        if len(text) > 20000:
            raise ValueError('Product excerpt exceeds the context limit')
        return Documento(source['id'], text, Fonte(tipo=source['tipo'], documento=url,
            dominio=domain, variante_descrita=reference,
            versao_data=source.get('versao_data'),
            localizacao='sha256:' + hashlib.sha256(bytes(data)).hexdigest()),
            tuple(source['atributos']), source.get('aliases', {}))
