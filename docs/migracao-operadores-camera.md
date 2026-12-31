# Migrar fluxos de câmera existentes

O conversor em `scripts/migrate_camera_operators.py` prepara uma cópia privada em JSON.
Rode-o na raiz do código do Toposync com as dependências das extensões instaladas.
O perfil residencial também precisa do conector Frigate atualizado no mesmo ambiente Python
para validar as políticas de gravação. A ferramenta trabalha sem iniciar o servidor, consultar
câmeras ou enviar dados. Os operadores antigos ficam fora do catálogo de execução.

## Preparar o inventário

Preserve uma cópia da instalação, das configurações, dos fluxos exportados e dos modelos
antes de atualizar. Mantenha o inventário e as cópias em uma pasta privada fora do repositório.
A configuração completa pode conter credenciais.

O controle de movimento precisa de um perfil explícito. Para a distribuição original,
use `{"motion_profile":"original"}`. Em falhas transitórias o fluxo continua analisando
o vídeo. Um vínculo inválido fecha o controle. Para a variante residencial, declare a
política efetiva de cada par câmera e fonte. Esse perfil mantém o controle fechado
sem confirmação. Use os identificadores existentes e confira os valores na instalação.

Este inventário ilustrativo combina movimento de um gravador com sensores de outra câmera.

```json
{
  "motion_profile": "residential",
  "segment_policies": [
    {
      "camera_id": "entrada",
      "source_id": "principal",
      "segment_policy": {
        "mode": "intensity",
        "poll_seconds": 4,
        "max_age_seconds": 25,
        "intensity_per_second": 3.5,
        "pulse_seconds": 8,
        "minimum_interval_seconds": 18
      }
    }
  ],
  "camera_event_bindings": [
    {
      "id": "sinais-patio",
      "camera_id": "patio",
      "source_id": "video",
      "server_id": "central",
      "active_max_age_seconds": 300,
      "sensors": [
        {"kind": "motion", "entity_id": "binary_sensor.movimento"},
        {"kind": "person", "entity_id": "binary_sensor.pessoa"},
        {"kind": "pet", "entity_id": "binary_sensor.animal"}
      ]
    }
  ]
}
```

- Use `recording` para exigir gravação, `bootstrap` para aceitar movimento de segmento
  recente na inicialização ou `intensity` para exigir o limiar por segundo. Só o último
  modo aceita `intensity_per_second`.
- Omitir as seções sem uso é permitido. Cada controle precisa de uma associação inequívoca.
  O controle de movimento por sensor exige `motion` e mantém a abertura por cinco segundos.
  O de pessoa ou pet exige `person` e `pet` e mantém a abertura por três segundos. Ambos
  consultam os sinais a cada segundo. O controle do gravador consulta a cada 250 milissegundos.
- A câmera e a fonte de vídeo precisam identificar a mesma origem nos dois lados da conexão
  de controle. Se a fonte estiver ausente em `camera.source`, a ferramenta pode resolver a
  fonte padrão pelo cadastro da configuração completa.
- O perfil, o servidor e os sensores vêm do inventário. Endereços e credenciais permanecem
  nas configurações privadas. O fluxo contém apenas os identificadores de referência.
  O controle ONVIF direto conserva seus eventos e parâmetros.

## Simular e gerar a cópia

```sh
python -m scripts.migrate_camera_operators copia.json --inventory inventario.json
python -m scripts.migrate_camera_operators copia.json --inventory inventario.json --output candidato.json
python -m scripts.migrate_camera_operators candidato.json --inventory inventario.json
```

O primeiro comando valida sem gravar. O segundo cria um arquivo novo após validar o conjunto
e recusa destinos existentes. O terceiro deve informar zero alterações. Para migrar apenas
o filtro ou a referência de gravação, omita `--inventory`.

Use preferencialmente o JSON completo com `settings` e `pipelines` para incorporar os
vínculos privados. A ferramenta também aceita um fluxo, um grafo de versão 2 ou uma
lista de fluxos ou grafos. Na conversão avulsa, cadastre no destino os vínculos indicados
pelo inventário antes de ativar. Execute o procedimento também nas cópias importáveis
e nos modelos que contêm grafos.

O conversor preserva identificadores, layout, conexões, políticas das filas e habilitação.
O controle passa a usar `camera.event_gate`. O filtro `vision.filter_size` mede os dois lados
da caixa em pixels do quadro de origem e inclui a igualdade aos limiares. A anotação
`camera.recording_reference` permanece na posição original do fluxo. O histórico de
ocorrências existentes não é processado pela ferramenta.

## Resolver bloqueios e validar a troca

Em caso de erro, o comando informa o índice do fluxo e, quando aplicável, o nó ou a linha.
Ajuste a cópia e rode novamente. Em Python, use atribuições estáticas da linguagem de
fluxos, chamadas diretas ou `op("nome.do_operador", ...)`, argumentos literais e
conexões com `|`. Use `_id` quando o mesmo operador aparecer mais de uma vez. A ferramenta
recompila o código convertido e confere os nós e conexões. Código dinâmico exige revisão.
Regenere fluxos gerenciados a partir da intenção antes de prosseguir. Revise expressões
que dependem de campos privados ou sinais simulados. Para filtrar pela abertura efetiva
da câmera, use `metadata.event_gate_open`.

Cada fluxo, inclusive desativado, e o conjunto habilitado passam pelo compilador. Um operador
ausente do catálogo usado pelo conversor impede a emissão da cópia. A compilação local
não verifica permissões da conta, disponibilidade da rede nem os sinais recebidos.
Valide esses itens em instalação isolada com os pacotes de destino. Confira também as
referências de gravação e a abertura, retenção e expiração de cada controle. Atualize
geradores e monitores externos que examinem nomes ou campos dos operadores.

Antes da troca, confira se a configuração de origem continua na mesma revisão. Pare a
execução antiga e atualize os pacotes e a configuração em conjunto. Se precisar voltar,
restaure ambos preservando o histórico e as ocorrências novas. Valide previamente a leitura
desse histórico pela versão escolhida para recuperação.
