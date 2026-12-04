# Contribuindo com o WayV

Contribuições são muito bem-vindas! Antes de abrir um Pull Request, siga as diretrizes abaixo.

## Diretrizes Obrigatórias do Projeto

1. **100% em RAM:** nunca grave histórico da área de transferência (texto ou imagem) em disco.
2. **Wayland-native:** não adicione dependências exclusivas de X11 (`xclip`, `xsel`, `pynput`, `python-xlib`, `tkinter`, `PyQt`).
3. **Sem polling ativo:** não use loops `while True` com `time.sleep` para monitorar o clipboard; utilize sinais/eventos assíncronos do GLib/Gio/GTK.
4. **Segurança:** toda entrada vinda da área de transferência, subprocesso ou socket deve ser tratada como não confiável (valide assinaturas, tamanhos e MIME types sensíveis).

## Ambiente de Desenvolvimento

```bash
git clone https://github.com/Kau4dev/wayv.git
cd wayv
```

Execute os testes e validações localmente:

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile src/*.py
bash -n install.sh uninstall.sh
python3 -m json.tool extension/wayv-bridge@wayv.local/metadata.json >/dev/null
```

## Fluxo de Pull Request

1. Crie uma branch descritiva (`feat/...`, `fix/...`, `security/...`).
2. Adicione ou atualize testes unitários em `tests/` cobrindo a alteração.
3. Garanta que todos os checks do CI passem sem warnings.
4. Descreva claramente o problema resolvido e o impacto na segurança/UX.
