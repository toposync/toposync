# Pose, pés e gestos

Recurso experimental, composto por operadores de visão e câmera. Estimativas não são medições físicas nem autorização para acionar dispositivos. Precisão em oclusões reais, gestos naturais, alvos e condições de vigilância precisa de qualificação independente na cena de uso.

## Configuração inicial

Para começar com pose e gestos de imagem, abra **Fluxos e detecções**, crie um fluxo desativado e escolha
**Adicionar nó → Observar pose e gestos**. O preset consulta os modelos instalados
no servidor selecionado e prepara câmera, detecção contínua, pose, acompanhamento,
gestos e notificação textual. Escolha a câmera na primeira etapa. A prévia de imagem e o registro das coordenadas têm controles separados na etapa de notificação.
Se faltar detector compatível ou pose, o rascunho permanece intacto e o editor
oferece preparar os modelos. Também é possível partir somente de uma etapa de câmera.
Para uma vista calibrada, selecione **Incluir e registrar corpo, pés e alvos apontados no mapa calibrado** antes de aplicar o preset. Ele usa MediaPipe Pose 33, vincula o estimador à composição e acrescenta hipóteses de pé oculto. A seleção de alvo usa o braço de um único gesto de apontar confirmado. O raio precisa intersectar a mesma entidade durante 0,3 segundo. Uma mudança de episódio, vista ou revisão do mapa reinicia essa confirmação. O mesmo ocorre se faltar a evidência de captura, se a imagem vencer ou se o intervalo sem receber quadros da pessoa ultrapassar a idade máxima configurada. Sem a calibração correspondente, os componentes espaciais informam o motivo da indisponibilidade. As filas após o rastreador conservam a última atualização de cada pessoa.

No editor de fluxos, escolha o servidor de processamento antes de preparar os modelos. Adicione as etapas nesta ordem:

```text
Usar câmera -> Detectar objetos (anotar todos os quadros) -> Estimar pose
 -> Acompanhar objetos -> Estimar pessoa e pés no mapa
 -> Reconhecer gestos ao longo do tempo -> Estimar alvo apontado no mapa
```

O detector fornece as pessoas; a pose não instala outro detector ou rastreador. Use `MediaPipe Pose 33` em Estimar pose e limite o número de pessoas conforme o orçamento da máquina. O artefato é baixado antes da execução, verificado pelo hash do manifesto e instalado no servidor escolhido. Ausente, incompatível ou com download falho não deve aparecer como pronto.

O recorte quadrado do MediaPipe pode incluir pessoas vizinhas. O backend rejeita a pose quando o centro estimado de ombros ou quadris, com score suficiente do modelo, contradiz a caixa da pessoa solicitada. Um índice de detecção de origem não basta para provar a associação anatômica. A rejeição deixa a pose indisponível para esse sujeito, em vez de transferir gestos do vizinho. Essa verificação não certifica identidade ou separação em toda oclusão: caixas sobrepostas e estimativas incorretas dentro da caixa ainda exigem avaliação com dados representativos.

Quando o MediaPipe processa várias pessoas na mesma imagem, o estimador de apoio também verifica a quem pode pertencer cada ponto do pé. Se toda a vizinhança de 7 × 7 pixels do ponto ficar fora da silhueta estimada para a pessoa e dentro da silhueta de outra detecção que cobre o ponto, o operador suspende a atualização daquele pé. O detalhe informa o conflito. Uma hipótese anterior de apoio estacionário continua sujeita ao prazo original e aos marcos ainda utilizáveis. A pose mantém as coordenadas e os escores recebidos do modelo. Apenas os nomes dos pontos em conflito acompanham a pose. As máscaras ficam em memória durante o processamento da imagem.

O manifesto fixa o modelo OpenCV Zoo na revisão `47534e27c9851bb1128ccc0102f1145e27f23f98`, com SHA256 `9d89c599319a18fb7d2e28451a883476164543182bafca5f09eb2cf767ed2f3f`. A configuração de entrada e o decodificador pertencem ao manifesto/backend, não ao fluxo do usuário. Os pesos não são incorporados ao pacote do Toposync. A procedência e as condições de código/pesos constam em `extensions/vision/manifests/mediapipe_pose_33.json`; isso não concede direitos sobre o modelo corporal GHUM nem sobre os dados de treinamento.

Prefira anotação contínua para manter gestos sustentados e detectar seu encerramento. Um filtro de movimento anterior pode suprimir as amostras necessárias. Depois que o rastreador separa os pacotes por pessoa, configure as conexões como **Mais recente por sujeito**, com capacidade suficiente para os sujeitos ativos; uma única fila que mantém apenas o último pacote pode apagar atualizações de outra pessoa. Nenhuma dessas etapas precisa de Salvar imagens.

### Alternativa experimental RTMPose-M Halpe26

O catálogo também oferece `RTMPose-M Halpe26 (experimental)` para pose bidimensional de corpo e pés. Selecione o servidor de processamento, abra o guia do modelo e baixe o arquivo ZIP da revisão fixada. Extraia `end2end.onnx` e envie esse arquivo pelo upload do modelo. Não envie o ZIP nem um checkpoint PyTorch. O manifesto fixa o ONNX de 55.685.444 bytes, SHA256 `26f3a19e61304a600dfb82d1001d41d24343b89fc70a33ffc84657e0b0bf2ecf`; o upload verifica hash e contrato antes de substituir um artefato existente. Não há download durante o primeiro frame nem redistribuição dos pesos pelo Toposync. Código, declaração de licença dos pesos e limites sobre dados de treinamento estão separados no manifesto.

Essa opção reutiliza as detecções de pessoas, sem outro detector ou rastreador. O esqueleto `halpe26` mantém nomes próprios, incluindo `big_toe`, `small_toe` e `heel`. Para a hipótese de apoio no chão, usa calcanhar e dedo grande, com `anchor_type=heel_big_toe_support_midpoint` e os nomes de origem em `support_landmark_names`; não afirma que o dedo grande é o ponto `foot_index` do MediaPipe. Contato físico permanece não verificado.

Os scores dos landmarks são respostas SimCC brutas, não probabilidades e não são comparáveis aos scores MediaPipe. Podem exceder 1 e são preservados. Gestos aceitam esse domínio somente quando esqueleto e `metadata.landmark_score_semantics=simcc_min_axis_maximum` concordam; o limiar mínimo configurado permanece inalterado e requer qualificação para cada modelo. O `score` legado da pose conserva a confiança da detecção de origem, indicada por `metadata.pose_score_source=source_detection`; não é uma confiança global da pose.

RTMPose-M Halpe26 não fornece profundidade nem landmarks 3D relativos. Portanto, não habilita apontamento espacial e não comprova consistência tridimensional de apoio para prever pés ocultos. MediaPipe permanece disponível para o caminho experimental que exige sua saída 3D relativa. Pré-processamento e decoder RTMPose seguem a transformação afim Python MMPose com padding 1,25 e entrada RGB 192×256, não o recorte arredondado do SDK MMDeploy. CPU é o único provider avaliado. Não há qualificação de precisão anatômica, gestos, oclusões ou paridade com o checkpoint PyTorch.

## Calibração e grandezas distintas

Posicione a câmera no espaço e mantenha esse espaço ativo. No editor de **Fluxos e detecções**, abra **Adicionar nó → Observar pose e gestos** e marque a opção de incluir o corpo, os pés e os alvos no mapa. Confira o espaço, escolha a câmera na planta e abra **Geometria métrica**. Se a câmera aparece várias vezes, escolha a instância a calibrar. É preciso ter permissão para editar o espaço.

Fechar a janela preserva o rascunho e devolve o foco à receita. A geometria fica no elemento do espaço, independentemente de salvar ou ativar o fluxo. Ativar uma vista atualiza sua entrada em `metric_calibrations` e preserva as outras vistas publicadas. Se houver referências antigas, a ação **Manter referências métricas separadas** permite copiá-las explicitamente. A calibração pela imagem e a geometria métrica têm estados separados. Uma transformação plana pronta não implica extrínsecos de câmera nem altura de ombro conhecida.

Informe parâmetros medidos da lente da fonte e resolução correspondentes. Os valores `fx/cx` são divididos por largura menos um; `fy/cy`, por altura menos um. Coeficientes de distorção são adimensionais e devem ser preenchidos, inclusive zeros medidos. Identidade permite o mapeamento plano legado, mas não fornece intrínsecos métricos. Dimensões sugeridas pela configuração da fonte não comprovam a resolução de uma calibração medida.

A imagem precisa ter sido decodificada pelo navegador e pertencer à fonte e vista atuais. Resoluções divergentes bloqueiam marcação e ativação; o editor mostra as dimensões observadas sem redimensionar intrínsecos automaticamente. Corrija a fonte ou informe a calibração correspondente. Alterar parâmetros invalida a solução anterior.

A marcação aceita clique ou teclado. Após **Marcar**, informe a posição horizontal e vertical da imagem entre 0 e 1, confirme e indique X e Z em metros na planta. **Salvar par** usa a mesma correspondência da marcação por clique.

Use ao menos seis pontos de ajuste no chão e dois pontos independentes de conferência. Pontos da imagem e do mapa precisam representar o mesmo lugar físico; não marque correspondências arbitrárias para obter estado pronto. Não extrapole além do domínio validado. Câmeras móveis exigem evidência de vista compatível no instante da imagem.

As saídas espaciais distinguem:

- Projeção corporal no chão: hipótese geométrica obtida do tronco e de um intervalo amplo de estatura, não a posição exata de um pé.
- Pé esquerdo e direito: hipóteses individuais de apoio. A combinação de calcanhar e ponta do pé não comprova contato físico.
- O raio de incerteza do pé é uma estimativa geométrica. Quando o modelo estima os dois marcos, ele corresponde à metade da distância projetada entre calcanhar e ponta, com mínimo de 6 cm. O campo `uncertainty_radius_calibrated` vale `false`. A cobertura probabilística desse raio ainda precisa de validação com contatos medidos. Durante a oclusão, a hipótese retida conserva as premissas da projeção inicial e acrescenta a de que o pé permaneceu apoiado sem dar outro passo.
- Pé oculto: previsão curta a partir de um apoio anterior com pose 3D compatível. Para formar a hipótese de apoio, o pé deve ficar por pelo menos 200 ms a até 4 cm da primeira posição da janela, com deslocamento de até 4 cm entre observações. A retenção limita a 25 cm o deslocamento projetado de quadris e ombros desde a última evidência, comparando-os às mesmas alturas plausíveis. Se o pé voltar a aparecer, começa uma nova janela. A incerteza cresce a partir da última observação visível. O prazo da previsão é contado desde essa imagem, tanto pelo tempo do vídeo quanto pelo da publicação. Vale o que vencer primeiro.
- Se a imagem perde todo o detalhe entre o apoio anterior e um ponto do pé inferido pelo modelo, o operador mantém apenas a previsão temporária enquanto ela for válida. Ao vencer o prazo, o pé fica sem posição. O detalhe da notificação indica a perda de informação visual.
- Alvo apontado: seleção espacial separada da localização corporal. Não substitui a âncora da pessoa.

O prior de estatura não identifica idade, gênero ou outro atributo demográfico. Não estreite o intervalo a partir de previsões anteriores. Sentado, deitado, pé elevado e posturas incompatíveis exigem abstenção. Ambiguidade monocular pode persistir mesmo com boa reprojeção: uma hipótese não vira medição por parecer plausível.

## Contratos para consumidores

| Campo | Semântica |
|---|---|
| `vision.poses` | Poses de imagem, esqueleto explícito, landmarks identificados, unidades e referencial. |
| `vision.pose_frame_packet_id`, `vision.pose_media_ts` | A localização e o apontamento exigem o identificador do pacote atual ou do pacote pai que originou a trilha, com diferença de até 1 ms entre o instante da pose e o da imagem. Sem esse vínculo, o operador não estima posição nem seleciona alvo. |
| `subject.id` | Identidade do evento individual do rastreador; não é reconhecimento biométrico. |
| `spatial.person_ground` | Corpo, hipóteses de cada pé, procedência, incerteza, prazo e motivos de indisponibilidade. |
| `vision.gestures` | Estado temporal, ator e evidência atual. O modo de eventos cria ciclo próprio do gesto, não confunde sua duração com a presença da pessoa. |
| `spatial.pointing` | Origem/direção tridimensional alinhadas ao mundo, candidatos, ambiguidade, alvo e diagnóstico. `actions_authorized` permanece falso. |
| `capture_evidence` | Proveniência da captura e publicação. Idade por publicação do decoder não equivale a idade física da exposição. |

Landmarks ausentes permanecem nulos no índice original. Coordenadas fora da imagem não são presas à borda no contrato novo. Ao analisar um recorte, um ponto estimado fora dele mantém a indicação `visibility=outside_image` mesmo se a posição projetada cair dentro do quadro completo. A estimativa original do corpo fica em `metadata.image_estimate`. O score da rede não é probabilidade calibrada nem prova de visibilidade. Representações legadas continuam disponíveis; não as use para inferir semântica mais forte do que fornecem.

Gestos exigem tronco utilizável, mas avaliam cada braço separadamente. `vision.gestures.side_evidence` distingue evidência `available` de `unknown` por lado; disponível não significa braço levantado nem visibilidade física comprovada. Um cotovelo ou punho incerto não invalida o outro braço. `hand_raised` afirma somente que o lado indicado atende à regra, sem afirmar que a outra mão está abaixada. `both_hands_raised` exige evidência positiva dos dois lados. Para iniciar mão levantada, o punho também deve ultrapassar a referência da cabeça ao longo do eixo do tronco; inclinar o corpo com as mãos à frente não basta. Uma ocorrência já iniciada conserva a tolerância de manutenção existente, até encerramento ou interrupção por falta de evidência.

Quando você já está com uma mão levantada e levanta a outra, o primeiro gesto continua ativo enquanto houver evidência e o segundo estiver em confirmação. Para iniciar o gesto bilateral, os dois punhos devem satisfazer o critério de entrada durante o tempo mínimo. Ao confirmar, o operador encerra o gesto anterior com o motivo `superseded_by_both_hands` antes de abrir o bilateral. A tolerância para manter uma mão erguida só se aplica ao episódio em curso.

O estado global é `active` somente com episódio confirmado e evidência positiva atual; `unknown` quando falta evidência e não há episódio atualmente sustentado; `none` quando a avaliação é completa e nenhum episódio está sustentado. Candidatos ainda em confirmação podem coexistir com `unknown` quando só um braço é utilizável. A perda de evidência interrompe a confirmação e o histórico de aceno daquele lado. Um episódio pode aguardar o prazo de liberação, mas recebe `evidence_current=false` imediatamente; ao expirar com evidência ausente, fecha com motivo `evidence_unavailable`, sem concluir que a mão baixou. Retorno após a lacuna não herda o limiar de saída de um episódio bilateral retido.

Um episódio cujo prazo de liberação venceu não pode ser reaberto nem emprestar seu limiar de manutenção à confirmação seguinte. Mesmo com cooldown zero, o próximo episódio exige novamente o limiar de entrada e a duração mínima.

Aceno não exige o gesto separado de mão levantada acima do ombro. Também pode
usar braço dobrado, antebraço voltado para cima e punho próximo à altura do ombro,
com reversões laterais relativas ao tronco. Postura estática, movimento corporal
sem movimento relativo do punho e braço abaixado não bastam. A regra continua
heurística: movimentos semelhantes junto ao rosto não comprovam intenção de
cumprimentar. O limiar de landmarks e a interrupção por evidência ausente permanecem.

Um ensaio com vídeo público de três pessoas acenando mostrou uma limitação real:
MediaPipe e rastreamento mantiveram três sujeitos, mas somente um produziu aceno
após separar as regras de postura. Os outros dois apresentaram landmarks
inadequados ou intermitentes para a regra temporal. Isso reprova o caso completo;
não qualifica acenos em grupos nem justifica reduzir a confiança para obter evento.

No mesmo trecho, RTMPose-M Halpe26 produziu aceno para os três sujeitos, mantendo
detector, rastreador, amostragem e configuração de gestos. A inspeção dos landmarks
em três instantes não mostrou transferência de braço entre sujeitos. O replay
das poses preservadas também passou com espelhamento das coordenadas e intervalos
alternados de 0,2/0,4 segundo; poses estáticas não produziram aceno. Essas variantes
testam as regras temporais, sem repetir inferência sobre imagens transformadas.
O vídeo já começa e termina durante o movimento: não comprova fronteiras físicas
do episódio, oclusões difíceis, falsos eventos por hora ou precisão geral. Esse
resultado limitado não troca automaticamente o modelo do preset.

Fonte do ensaio: [HandWaveExample.webm, NMu11er](https://commons.wikimedia.org/wiki/File:HandWaveExample.webm),
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).
Foram amostrados 26 quadros do vídeo de 5,2 segundos; o arquivo original permaneceu
inalterado e não é distribuído com o produto.

Geometria métrica usa metros e eixos `x_y_up_z`. A saída tridimensional relativa ao quadril do modelo não é, sozinha, uma coordenada do mapa. Apontamento requer alinhamento geométrico, escala, translação, reprojeção compatível, apoio condicional atual e calibração correspondente. Paredes usadas como oclusores/alvos precisam de altura física explícita; a altura visual do tema não é uma medida.

Em **Direção de apontamento**, o padrão usa a direção do cotovelo ao punho e inicia o raio no punho. A opção **Da cabeça à ponta do indicador** usa o ponto médio entre as orelhas e inicia o raio na ponta estimada do indicador. As duas opções exigem um braço estendido. A segunda verifica se os três marcos adicionais coincidem com a imagem sob o mesmo alinhamento do corpo, exige pixels observáveis com contraste local nesses marcos e propaga a incerteza do apoio até o dedo. Se a máscara da pessoa classificar toda a vizinhança de um desses marcos como fundo, o operador suspende o raio. Quando falta evidência, a saída explica o motivo. O campo `spatial.pointing.ray_method` registra a opção usada. A seleção de uma entidade continua condicionada à geometria do mapa e à interseção do raio central.

No modo automático, um braço alinhado ao tronco, com o punho a até um comprimento de antebraço do próprio quadril, precisa de um gesto atual para indicar um alvo. Selecionar o lado explicitamente permite examinar esse movimento. Se dois braços atenderem à geometria, um único gesto de apontamento ativo pode indicar o lado. O gesto deve ter evidência atual para o mesmo sujeito, câmera, fluxo e instante. Use o operador de gestos em modo de anotação antes do apontamento para habilitar essa escolha. O raio continua dependendo da pose 3D. Quando falta evidência para desempatar, o operador informa ambiguidade.

`CLOSE`, idade excessiva, mudança de vista/calibração, troca de geração de captura ou identidade invalidam derivados. Consumidores devem expirar o que mostram sem renovar o prazo ao renderizar, receber novamente ou abrir uma notificação antiga. Não sobreponha uma pose à última miniatura disponível sem comprovar que imagem, captura e transformações correspondem.

Na execução distribuída, a captura, a detecção, a pose e o rastreamento podem rodar
no servidor de processamento. Os operadores de pessoa/pés e de apontamento
usam a composição e a calibração na origem. Reconhecimento de gestos e filtros
de expressão também podem rodar na origem quando recebem dados desses operadores.

Na execução por servidor de processamento, perder a conexão encerra as observações
da origem afetada e descarta suas filas. O fechamento sintetizado pela origem usa
`shutdown_synthesized`; não é uma confirmação enviada pelo servidor desconectado.
Após reconectar, novas amostras iniciam novas observações, sem acrescentar a
indisponibilidade à duração anterior. Uma reconexão transitória pode conservar o
mesmo sujeito remoto, mas não reabre o registro de notificação já fechado. Reiniciar
o rastreador gera novos identificadores de evento e stream; `event_code` é somente
o número sequencial de exibição, não uma identidade persistente.

Ao desativar o último fluxo de um servidor alcançável, a origem solicita o
encerramento da instância que configurou. Se a instância tiver mudado, o servidor
recusa essa solicitação e preserva o grafo mais recente.

Servidores atualizados identificam a época dos eventos em `event_epoch`. O cursor
de retomada e o reconhecimento de recebimento usam essa época para não confundir
contadores reiniciados; mensagens de outra época ou duplicadas não são admitidas.
Depois de negociar uma época, mensagens sem essa informação também são ignoradas.
Compatibilidade legada sem época não oferece essa proteção. O reconhecimento
confirma admissão na fila, não execução do consumidor. Falha isolada desse
reconhecimento não encerra o canal de dados nem garante entrega exatamente uma vez.

As pontes distribuídas preservam as políticas do grafo atual. Antes de separar
destinos, a fila intermediária não compacta atualizações de sujeitos: um pacote
para outro destino não pode substituir o pacote aguardado. A política configurada
volta a valer após esse roteamento. Isso não garante entrega de todas as atualizações
sob saturação; os limites de fila e os timeouts continuam observáveis.

Os eventos do rastreador incluem `subject.lifecycle_epoch` e
`subject.lifecycle_sequence`: uma época aleatória por instância do produtor e
uma sequência crescente por stream. Reconexão preserva a época enquanto o produtor
continua vivo; reinicialização cria outra época. Esses campos não alteram a
identidade do evento nem representam identidade biométrica ou tempo de captura.

Os operadores espaciais e de gestos compactam encerramentos em intervalos exatos
por origem, câmera e época. Mais de 4096 sujeitos consecutivos podem ser encerrados
sem saturar o registro; pacotes atrasados desses sujeitos continuam recusados.
Lacunas permanecem abertas, permitindo sujeitos anteriores ainda ativos e um
OPEN atrasado que nunca foi encerrado. Uma sequência pode ser reutilizada em uma
nova época; pacotes da época antiga continuam sujeitos ao registro antigo. Depois
de receber esse contrato de uma origem, amostras sem época/sequência são recusadas.

A memória continua limitada: até 4096 intervalos terminais ou identidades legadas,
4096 descritores ativos e 4096 escopos de origem por instância. Encerramentos muito
fragmentados ou muitas épocas podem alcançar `closed_subject_capacity_reached`;
a instância então se abstém até reinicialização, sem esquecer identidades. Não há
banco de dados crescente em disco. Produtores legados sem sequência ainda têm o
limite de 4096 encerramentos. O replay de 5000 sujeitos verifica os operadores e
a retenção terminal; não qualifica precisão física nem carga sustentada real.

## Campos opcionais em notificações

`core.notify` mantém o payload legado por padrão. No painel avançado, **Campos adicionais do payload** permite incluir caminhos específicos, por exemplo `vision.poses` e `spatial.person_ground`. Cada caminho usa identificadores separados por pontos, sem curingas; são permitidos até 16 caminhos de 256 caracteres.

Os dados selecionados ficam em `notification.payload.data`. `data_projection` informa disponibilidade por caminho. Limites de profundidade, quantidade e tamanho são aplicados à projeção: profundidade 16, 8192 nós JSON e 128 KiB incluindo diagnóstico. Um valor inválido ou excessivo é omitido integralmente, não truncado em uma coordenada aparentemente válida. Mudanças dos campos selecionados participam da detecção de atualizações, respeitando o intervalo da notificação.

Corpo e pés no mapa não dependem de adicionar o operador de apontamento ou de gestos. `camera.person_ground_estimate` inclui `map_revision` em `spatial.person_ground`, vinculado à mesma composição persistida que forneceu a calibração. A interface confere essa revisão e os elementos exibidos antes de desenhar; chão e apontamento de revisões divergentes são recusados. Calibração inline sem vínculo comprovado ao mapa não autoriza sobreposição espacial. Observações anteriores que carregam a revisão somente no apontamento continuam compatíveis. O campo adicional permanece dentro do caminho `spatial.person_ground`, sem ampliar a seleção de 16 caminhos nem persistir imagens.

Esse transporte é opt-in e persiste metadados na notificação; não grava pixels nem cria referência de imagem. O renderer precisa verificar identidade, instante e validade dos campos antes de desenhar. A aparência de uma notificação não demonstra a precisão do estimador.

Ao selecionar `vision.poses` em `include_payload_paths`, a notificação grava as coordenadas das articulações no SQLite durante a observação. O fechamento substitui os dados exibidos, mas coordenadas anteriores podem permanecer no arquivo do banco e no diário de escrita (WAL). O preset novo registra o gesto e conserva o último episódio confirmado de cada classe e lado, com início e encerramento quando observado, inclusive ao reabrir o histórico. Cada pé tem validade própria e o apontamento expira junto com o apoio que sustenta a geometria. Para configurar manualmente o registro de gestos, selecione `vision.gestures` e os campos de identificação necessários, omitindo `vision.poses` e seu caminho pai `vision`. A opção de imagem efêmera controla os pixels separadamente.

A duração de uma notificação de pipeline é o intervalo recebido **até a última atualização publicada**, não um relógio que continua contando sem novos frames. `event.started_ts`, `ts` e `duration_seconds` mantêm a linha temporal do episódio; `time_basis` distingue mídia de fallback em `packet_created_at`. Valores de mídia não são datas Unix, mesmo quando sua magnitude se parece com uma data. Amostras atrasadas não reduzem a duração; fechamento sem frame, shutdown e recuperação após reinício não acrescentam tempo sem evidência. O runtime considera também amostras suprimidas por deduplicação ou intervalo ao publicar o fechamento. Mudança conhecida de domínio, instância ou geração da captura torna a duração indisponível (`duration_status: clock_changed`); não soma relógios distintos. Sem metadados de época, não é possível distinguir um seek não declarado de uma amostra atrasada. Datas civis `createdAt` e `updatedAt` continuam separadas para histórico e ordenação operacional. Registros antigos sem base temporal explícita não são extrapolados pelo relógio do navegador.

Se um fechamento contém timestamp, mas perde a referência da captura usada pelo
intervalo, a duração conserva a última amostra comprovada. Esse timestamp terminal
não prolonga o intervalo; ausência de referência não é, sozinha, mudança de relógio.
Uma referência explicitamente conflitante continua tornando a duração indisponível.

Para usar o renderer experimental da extensão de câmeras, conecte **Enviar notificação**
ao fim do fluxo, use o tipo `com.toposync.cameras.human_observation` e selecione os
seguintes caminhos no painel avançado:

```text
subject
camera_id
source_stream_id
capture_evidence
vision.poses
vision.pose_media_ts
vision.pose_frame_packet_id
vision.gestures
spatial.person_ground
spatial.pointing
spatial.camera.status
spatial.camera.frame_packet_id
spatial.camera.camera_id
spatial.camera.composition_id
spatial.camera.physical_view_id
spatial.camera.geometry.calibration_digest
```

Mantenha a chave por `subject.id` e a fila por sujeito. Atualizações devem chegar dentro
da validade da evidência; um intervalo de notificação de um segundo excede o limite
de exibição de 750 milissegundos. Diminuir o intervalo não comprova latência do fluxo.
Prioridade silenciosa mantém histórico, mas não aparece na lista normal.
Para inspecionar a prévia, use prioridade baixa, habilite esse filtro na lista e
abra os detalhes da notificação. A lista mostra apenas um resumo; a imagem efêmera
pertence ao detalhe selecionado. No detector, selecione **Pessoas** em **Objetos de
interesse** e mantenha o modo de anotação, evitando notificações humanas para outros
objetos da cena.

Os detalhes separam corpo, cada pé, gesto e candidatos a alvo. A representação 2D
continua limitada à âncora corporal; não equivale à representação 3D de pés e cone.
Para a prévia experimental sincronizada, habilite a opção de imagem efêmera no
painel de notificação e mantenha as atualizações em tempo real. Em um grafo
distribuído, insira **Preparar prévia da notificação** depois da última etapa
que consome pixels brutos e antes da travessia para a origem. Escolha a mesma
imagem nessa etapa e na notificação (por padrão, `main`). A etapa substitui
apenas essa imagem no ramo de saída por bytes compactos, mantendo dimensões,
captura e identidade do evento. Se a imagem estiver privada, expirada ou
inválida, o evento segue sem a imagem selecionada. Ramos paralelos continuam
recebendo seus pixels originais.
Por padrão, a imagem efêmera está desabilitada.
Somente o detalhe selecionado recebe a imagem do mesmo pacote; lista, histórico e
banco continuam sem pixels. Fechar o detalhe, desconectar ou expirar a captura
descarta a imagem. Nenhuma miniatura antiga é usada como substituta.

O transporte aceita imagens de até 256 KiB e 2.097.152 pixels, com validade máxima
de 750 milissegundos desde a publicação da amostra na origem. Isso não comprova o
instante de captura física. Nesta versão, somente imagens completas com geometria
identidade são aceitas; recortes e transformações não recebem fallback. A pose só
aparece após conferir identidade, captura, geometria e dimensões decodificadas.
Pontos vazados e linhas tracejadas representam estimativas, não contato ou
visibilidade comprovados. Landmarks externos são omitidos do desenho e contados,
sem alterar suas coordenadas. Há limite de 16 detalhes com imagem por processo;
cada um mantém apenas a atualização mais recente.

A jornada completa e a qualificação visual permanecem experimentais. O caminho
foi testado com JPEG real e testes de componentes; isso não substitui a inspeção
integrada no navegador com o fluxo e o modelo reais.

As sobreposições verificam a revisão persistida do mapa e os elementos exibidos.
Essa verificação vale no máximo 100 milissegundos desde o início da consulta e é
reavaliada após 50 milissegundos, sem prolongar a validade da captura. Consultas
compatíveis não apagam nem reconstroem a geometria. Falha, mudança conhecida ou
prazo esgotado oculta a sobreposição; resposta atrasada não a revalida. A checagem
não é atômica com edições no servidor: existe uma janela limitada entre consultas.
O custo de até 20 consultas por segundo por sobreposição ativa ainda precisa ser
qualificado com múltiplos sujeitos e vistas. Não usar esse mecanismo para autorizar
ações físicas.

## Diagnóstico e recuperação

- Sem pose: verifique detecções de pessoas, modelo pronto no servidor escolhido, artefato de entrada e limite de pessoas.
- Sem identidade: coloque Acompanhar objetos antes dos operadores temporais por pessoa.
- Sem localização: examine o motivo em `spatial.person_ground`; confira fonte física, lente, pontos independentes, domínio e idade da captura.
- Sem alvo: diferencie câmera métrica ausente, apoio incompatível, pose tridimensional insuficiente, reprojeção rejeitada, nenhum candidato e vários candidatos. Não force o candidato mais próximo.
- Falha ao salvar: o rascunho permanece editável com o erro exposto; corrija a configuração ou o modelo e salve novamente.
- Dados antigos: não aumente a tolerância de idade para ocultar congestionamento. Examine tempo de inferência, idade na origem, filas e descartes separadamente.

Para voltar ao fluxo anterior, desative o fluxo, remova os nós novos e reconecte detecção/rastreamento/mapeamento anteriores. Preserve uma cópia da configuração original. Verifique encerramento dos sujeitos e ausência de sobreposições antigas antes de reativar. Não é necessário excluir calibrações nem apagar modelos para desabilitar a funcionalidade.

No editor de topologia, Tab percorre nós e conexões; Enter seleciona o item e abre seu painel, e Escape limpa a seleção. Excluir um nó também remove suas conexões, sem reconectar os vizinhos automaticamente. Para conectar sem arrastar, selecione o nó de origem e use **Conectar nós** no painel: escolha a porta de saída e o nó/porta de destino, depois **Conectar**. Entradas ocupadas e ciclos são rejeitados sem alterar o grafo. Novas conexões usam as políticas de fila padrão dos operadores; confira essas políticas no painel da conexão antes de salvar. **Desfazer** recupera a edição anterior ainda disponível no histórico local; **Salvar** persiste o fluxo.

## Limites de evidência

Testes sintéticos validam contratos e matemática, não acurácia em pessoas reais. Paridade com a implementação de referência valida o processamento do artefato, não a anatomia. Uma imagem estática repetida pode testar a execução, mas não mede gestos temporais, trocas de identidade, passos ocultos nem falsos eventos por hora. Um ensaio curto de latência não aprova estabilidade prolongada. Qualifique separadamente corpo, cada pé, contato, direção e entidade, com cobertura e abstenção explícitas.


### Evidência de mão para acenos

A opção **Estimar mãos para reconhecer acenos** (`estimate_hands`) vem desligada. Marque-a ao criar o fluxo em **Observar pose e gestos** ou abra o nó **Estimar pose** para alterá-la depois. O painel consulta o servidor de processamento selecionado para esse nó.

1. Clique em **Instalar** para cada modelo que falta, **MediaPipe Palm Detection** e **MediaPipe Hand 21**. Aguarde o estado **pronto** nos dois.
2. Se o painel oferecer **Reinstalar** para um arquivo inválido, acione esse botão e aguarde **pronto**. O reparo substitui o arquivo no servidor selecionado.
3. Clique em **Salvar** para persistir a opção no pipeline. Ao trocar o servidor de processamento, confira o estado dos dois modelos no novo destino.

Com a opção ligada e pesos ausentes, a pose corporal continua disponível e `vision.hand_status` informa `models_unavailable`. Se um arquivo falhar na validação, a pose corporal continua disponível com `vision.hand_status=models_invalid`. Reinstale o modelo pelo editor. O pipeline volta a estimar mãos ao receber um quadro com pessoa após o reparo. O estado `empty` indica que aquele quadro terminou sem uma mão associada.

As mãos associadas aparecem em `vision.poses[].hands`, com lado corporal e 21 marcos em coordenadas normalizadas da imagem original. A associação exige um único punho compatível na cena. O operador de gestos pode confirmar um aceno por inversões sucessivas da orientação de uma palma aberta. Ele aplica o tempo mínimo configurado e usa o mesmo evento por pessoa e lado que o reconhecimento pelo braço.

Ao montar a receita, o editor verifica os dois modelos no servidor escolhido. Quando um deles exige preparo, é possível instalá-lo ou repará-lo ali, verificar novamente e aplicar a receita. **Continuar somente com pose corporal** mantém o reconhecimento por braço. Para uma fonte nova com estimativa de mãos, a receita pede 12 quadros por segundo. Fontes existentes conservam a cadência configurada.

### Ocorrências e relógio dos episódios

Na lista, **Agora** identifica um gesto confirmado com evidência vigente da pessoa naquela câmera. Após a expiração, o cartão pode mostrar o último gesto confirmado da ocorrência. No detalhe, cada episódio mostra sua duração e, quando a fonte identifica o relógio, seu início e fim.

A fonte pode declarar em `media.time_reference` que `media.ts` é o horário Unix observado no servidor (`kind: host_observation`) ou uma posição em segundos desde o início de uma gravação identificada (`kind: video_position`, com `recording_id`). O horário do servidor corresponde à observação local do quadro. A extensão conserva a referência em `vision.gestures.episode_history.episodes[]`. Episódios legados continuam legíveis pela duração.
