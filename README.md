# CPU Thermal Control

Controlador térmico portátil para Linux, com interface gráfica em Python e Tkinter. Ajusta o limite máximo de frequência da CPU conforme a temperatura, sem instalar serviços nem iniciar automaticamente com o sistema.

## Como usar

No Pop!_OS, Ubuntu e derivados, se necessário:

```bash
sudo apt install python3-tk pkexec
```

Baixe o arquivo `CPU-Thermal-Control.py` e execute:

```bash
python3 CPU-Thermal-Control.py
```

Ou execute como administrador para não solicitar autorização durante o uso:

```bash
sudo python3 CPU-Thermal-Control.py
```

- **Ligar:** ativa o controle térmico.
- **Desligar:** encerra o controle e restaura o teto máximo de frequência do hardware.
- **Aplicar e salvar:** atualiza os limites personalizados.
- Fechar a janela encerra o controlador.

## Limites padrão

| Temperatura | Frequência máxima (%) |
|---|---:|
| Abaixo de 60 °C | 100% |
| 60 °C | 90% |
| 65 °C | 80% |
| 70 °C | 70% |
| 75 °C | 60% |
| 80 °C | 40% |
| 85 °C | 20% |
| 90 °C | 0% |

Histerese padrão de 3 °C. A escala é calculada automaticamente usando os limites mínimo e máximo de frequência informados pelo kernel. 0% representa o menor clock, não o desligamento da CPU.

## Compatibilidade

Linux com driver `intel_cpufreq` e sensor `coretemp`. Desenvolvido para o Intel Core i7-3770 no Pop!_OS. Outros drivers e sensores ainda não são suportados nesta versão.

Não substitui as proteções térmicas do hardware nem um sistema de refrigeração adequado. Evite executar outro controlador de frequência simultaneamente. A frequência máxima permitida não é necessariamente a frequência real instantânea da CPU.
