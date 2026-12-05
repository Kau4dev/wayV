# WayV

> Gerenciador de área de transferência leve, **100% em memória RAM** e nativo para **Ubuntu / GNOME Shell sobre Wayland**, com interface pop-up translúcida inspirada no `Win + V` do Windows 11.

![Wayland Native](https://img.shields.io/badge/Wayland-Native-2ea44f?style=flat-square&logo=wayland&logoColor=white)
![GNOME Shell](https://img.shields.io/badge/GNOME%20Shell-46%E2%80%9350-4a86cf?style=flat-square&logo=gnome&logoColor=white)
![GTK4 & libadwaita](https://img.shields.io/badge/GTK4%20%2B%20libadwaita-Adw%201-3584e4?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)

---

## Por que o WayV?

No GNOME sobre Wayland, compositores bloqueiam a leitura do clipboard por aplicativos em segundo plano e o Mutter não implementa `wlr-data-control` (fazendo ferramentas como `wl-paste --watch` falharem). Ao mesmo tempo, vários gerenciadores tradicionais ainda dependem do XWayland ou gravam seu histórico em texto puro no disco.

O **WayV** resolve isso com uma arquitetura limpa, reativa e focada em privacidade:

- **100% em memória RAM:** zero SQLite, zero JSON e zero arquivos temporários. Encerrou o processo ou desligou o PC, todo o histórico desaparece.
- **Pop-up translúcido, arrastável e persistente:** construído com **GTK4 + libadwaita (`Adw 1`)**, cantos arredondados, adaptação automática ao tema claro/escuro, arraste pela barra de título (lembrando a posição durante a sessão) e modo sempre visível no topo para colar vários itens em sequência.
- **Colagem automática no alvo marcado:** ao clicar em um card (ou pressionar `Enter`), o item é copiado, promovido para o topo (índice `0`) e colado automaticamente na janela ativa anterior (`Ctrl + V` em apps padrão ou `Ctrl + Shift + V` detectado automaticamente em terminais) sem fechar o WayV.
- **Texto e Imagens (PNG):** prévia de até 3 linhas para textos e miniatura otimizada em cache para capturas de tela.
- **Cache LRU + Fixar (Pin):**
  - Novos itens e itens selecionados vão automaticamente para o topo (índice `0`), com deduplicação por conteúdo (SHA-256).
  - Até **30 itens não fixados** e **20 fixados**, protegidos por um orçamento global de memória (64 MiB).
  - Itens fixados ficam protegidos contra o limite de capacidade e contra o botão **Limpar tudo**.
- **Atalho global `Super + V` e abertura inteligente:** abre próximo ao cursor na primeira vez e respeita a posição onde você moveu a janela; fecha apenas pelo botão `✕`, `Esc` ou `Super + V`.

---

## Segurança e Privacidade por Padrão

Cada camada foi auditada segundo o modelo de ameaças **STRIDE** (veja detalhes em [SECURITY.md](SECURITY.md)):

| Camada | Proteção Implementada |
|---|---|
| **Comunicação GNOME ↔ Daemon** | Socket Unix privado (`$XDG_RUNTIME_DIR/wayv/bridge.sock` com permissão `0600` em diretório `0700`) e autenticação mútua via `SO_PEERCRED` (`UID` + processo `gnome-shell` / `wayv`), evitando exposição em sinais D-Bus públicos. |
| **Gerenciadores de Senha** | Bloqueio automático de MIME types confidenciais (`x-kde-passwordManagerHint`, `x-gnome-passwordManagerHint`, `application/x-keepassxc-secret`, `org.nspasteboard.ConcealedType`, etc.) em todos os backends. |
| **Proteção da RAM do Processo** | `RLIMIT_CORE = (0, 0)` e `prctl(PR_SET_DUMPABLE, 0)` na inicialização, impedindo gravação de core dumps em disco e leitura via `ptrace`/`/proc/<pid>/mem`. |
| **Proteção contra PNG Bombs e DoS** | Validação binária de assinatura PNG e dimensões `IHDR` (`<= 8192×8192`, `<= 16 MP`) antes da decodificação em `Gdk.Texture`, leitura limitada de streams, prévia Pango limitada a 320 caracteres (`use_markup=False`) e orçamento máximo de RAM. |
| **Modo Privado & Bloqueio de Tela** | Botão de pausa na barra superior para suspender capturas temporariamente e ocultação/pausa automática ao bloquear a tela (`org.gnome.ScreenSaver`). |

---

## Arquitetura

```mermaid
flowchart LR
    GS["GNOME Shell (Wayland)<br/>wayv-bridge@wayv.local<br/>Meta.Selection + St.Clipboard"] <-->|"Socket Unix privado (0600)<br/>SO_PEERCRED + Framing binário"| MON["ClipboardMonitor<br/>(Bridge + GDK4 + wl-paste fallback)"]
    MON -->|"Filtro MIME sensível +<br/>Validação IHDR PNG"| STATE["ClipboardState<br/>100% RAM (LRU + Pin + SHA-256)"]
    STATE -->|"Observer"| UI["WayVWindow<br/>GTK4 + libadwaita (360×480)<br/>Glassmorphism Light/Dark"]
    USER["Atalho Super + V"] -->|"D-Bus --toggle"| UI
```

1. **Extensão GNOME Shell (`extension/wayv-bridge@wayv.local`):** escuta `Meta.Selection::owner-changed` no compositor, filtra MIME types sensíveis e envia eventos pelo socket Unix privado `0600`, além de posicionar o pop-up próximo ao ponteiro do mouse.
2. **GDK4 (`Gdk.Clipboard`):** sinal `changed` e leitura assíncrona limitada sempre ativos como camada complementar.
3. **Fallback `wl-paste --watch`:** ativado automaticamente via `Gio.Subprocess` (orientado a eventos, sem polling) em compositores `wlroots` (Sway/Hyprland) quando a extensão GNOME não está presente.

---

## Instalação Rápida (Ubuntu / GNOME)

### Pré-requisitos
- Ubuntu 24.04+ / 26+ com GNOME Shell (Wayland)
- Python 3.12+
- Pacotes do sistema (instalados automaticamente pelo script no Ubuntu/Debian):
  `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `wl-clipboard`

### Instalar

```bash
git clone https://github.com/Kau4dev/wayv.git
cd wayv
./install.sh
```

O que o [install.sh](install.sh) faz:
1. Verifica e instala as dependências via `apt` (em distros Debian/Ubuntu).
2. Instala o código em `~/.local/share/wayv/src/` com permissões restritas.
3. Cria o executável seguro `~/.local/bin/wayv`.
4. Configura o autostart em `~/.config/autostart/wayv.desktop`.
5. Instala e habilita a extensão `wayv-bridge@wayv.local` em `~/.local/share/gnome-shell/extensions/`.
6. Libera `<Super>v` de `org.gnome.shell.keybindings toggle-message-tray` (mantendo `<Super>m` para notificações) e vincula **`Super + V`** a `~/.local/bin/wayv --toggle`.

> **Importante:** na primeira instalação no GNOME Wayland, **encerre a sessão (Logout) e entre novamente** para que o GNOME Shell carregue a extensão `wayv-bridge@wayv.local` e inicie o daemon automaticamente.

### Desinstalar

```bash
./uninstall.sh
```

---

## Uso e Atalhos

| Ação / Atalho | Comportamento |
|---|---|
| `Super + V` | Abre ou oculta a janela flutuante (perto do cursor ou na última posição arrastada) |
| **Arrastar cabeçalho** | Move o painel flutuante livremente pela tela e lembra a posição na sessão |
| `↑` / `↓` | Navega pelos itens do histórico |
| `Enter` ou **Clique** | Copia o item, promove para o topo (índice `0`) e cola automaticamente no app marcado (`Ctrl + V` / `Ctrl + Shift + V`) mantendo o painel aberto |
| `Esc` ou botão **✕** | Fecha/oculta a janela mantendo o daemon ativo em RAM |
| **Alfinete (Pin)** | Fixa/desafixa o item (protege contra limite de 30 itens e *Limpar tudo*) |
| **Pausar (⏸)** | Ativa/desativa o modo privado (suspende novas capturas temporariamente) |
| **Limpar tudo** | Remove todos os itens não fixados |

### Uso Manual via CLI

```bash
# Inicia o daemon em segundo plano (sem abrir janela)
wayv --daemon

# Alterna abrir/ocultar a janela pop-up via D-Bus
wayv --toggle
```

---

## Estrutura do Projeto

```text
wayv/
├── .github/workflows/ci.yml           # Pipeline de CI (testes, sintaxe Python/Bash/JS)
├── extension/
│   └── wayv-bridge@wayv.local/
│       ├── extension.js               # Ponte Unix socket (0600) + posição no cursor
│       └── metadata.json              # Metadados GNOME Shell 46–51
├── packaging/
│   └── wayv.desktop               # Template XDG Autostart
├── src/
│   ├── __init__.py
│   ├── main.py                        # Adw.Application (--daemon / --toggle) + hardening
│   ├── protocol.py                    # Framing binário seguro e filtro de MIME sensíveis
│   ├── state.py                       # Motor LRU in-memory, pin, deduplicação e guardas PNG
│   ├── clipboard_monitor.py           # Monitor reativo (Unix socket + GDK4 + wl-paste)
│   ├── ui.py                          # Janela flutuante GTK4/Adwaita, cache e atalhos
│   └── style.css                      # Glassmorphism adaptável Light/Dark
├── tests/
│   ├── test_state.py                  # Testes unitários do motor de estado e PNG bomb guard
│   └── test_security.py               # Testes de protocolo, filtros MIME e preview Pango
├── CONTRIBUTING.md
├── LICENSE
├── SECURITY.md
├── install.sh
└── uninstall.sh
```

---

## Testes e Verificação

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile src/*.py
bash -n install.sh uninstall.sh
```

---

## Troubleshooting (Wayland / GNOME)

- **Copiei algo em outro app e não apareceu antes de eu abrir o pop-up:**
  Verifique se a extensão companheira está ativa:
  ```bash
  gnome-extensions list --enabled | grep wayv-bridge
  ```
  Se não estiver listada após instalar, faça logout/login e execute `gnome-extensions enable wayv-bridge@wayv.local`.
- **O atalho `Super + V` abre a bandeja de notificações do GNOME:**
  Confirme que `<Super>v` foi removido de `toggle-message-tray`:
  ```bash
  gsettings get org.gnome.shell.keybindings toggle-message-tray
  # Esperado: ['<Super>m']
  ```
- **Verificar se há exatamente 1 daemon em execução:**
  ```bash
  pgrep -fa "wayv/src/main.py"
  ```

---

## Licença

Distribuído sob a licença **MIT**. Consulte [LICENSE](LICENSE) para mais informações.
