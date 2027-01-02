# Pontos de navegação — MVP de preparação validado, 06/11/2026

## Objetos externos em uma referência fixa — 01/01/2027

O operador de mapeamento aceita a caixa individual de `camera.tracked_objects`
sem abrir o vídeo quando a referência ativa usa o plano da imagem original
com enquadramento fixo e integral. A câmera, a transmissão, a vista física e
as dimensões do catálogo devem corresponder à observação e à calibração.
O provedor deve fornecer a caixa em pixels da imagem original no instante
`frame_time` e indicar `geometry_safe=false` se não puder garantir essa relação.

A projeção usa o centro inferior da caixa dentro do polígono calibrado.
O resultado identifica a origem com `pose_evidence=fixed_external_observation`.
Uma caixa fora do polígono, uma transformação da imagem ou uma câmera móvel
deixam a ocorrência sem posição. A observação não comprova exposição da área,
cobertura física ou precisão em campo.

## Consulta de referências estáticas — 01/01/2027

A consulta reaproveita a validação de uma máscara integral em tons de cinza
quando os bytes do PNG conferem. A geometria, a revisão e a identidade
da origem continuam sendo verificadas a cada consulta. Uma alteração na
cópia do mapeamento exige recalcular os limites exibidos. Uma máscara de
origem incompleta bloqueia o uso da referência.

Os testes locais usam uma captura simulada. A mudança não certifica
cobertura nem altera os critérios de aquisição ou de controle físico.

## Consulta e controle da panorâmica ao vivo — 31/12/2026

A vista abre com navegação local. O operador pode ampliar e deslocar
a imagem sem mover a câmera. O botão **Controlar câmera** habilita
o apontamento, os atalhos e os ensaios ópticos quando a sessão
tem permissão. A consulta de um aviso permanece em modo de leitura,
inclusive se a câmera consultada já estava aberta.

Ocultar o painel, trocar a referência ou reconectar encerra o modo
de controle. Se houver movimento em andamento, o cliente solicita
a parada antes de encerrar a sessão. Ao voltar, o vídeo e as consultas
de estado podem retomar sem reenviar o destino.

Os ensaios com vídeo sintético e respostas simuladas verificaram
a navegação local, a seleção, a ocultação e a retomada em Chromium
e WebKit. A parada física e a cobertura da panorâmica continuam
dependentes da confirmação no equipamento.

## Interrupção de vídeo durante uma rota por preset — 27/12/2026

Se a observação detectar deslocamento e o quadro seguinte chegar após
uma lacuna, o navegador pode comparar a vista atual com a imagem anterior
ao comando. A rota exige um recibo de preset válido, a mesma origem de
vídeo, a mesma geração do decodificador e correspondências distribuídas.
A comparação ocorre uma vez, dentro do prazo original, sem repetir o comando.

Quando a comparação confirma deslocamento, a medição de estabilidade
recomeça com quadros distintos. A parada, a localização na panorâmica,
o enquadramento no zoom e a volta à Guarda mantêm suas verificações.
O ensaio combinou imagens reais de partida e destino com uma sequência
simulada. A validação física dessa recuperação continua pendente.

## Continuidade após falha de leitura do PTZ — 27/12/2026

Durante uma interrupção curta, o operador pode preservar a evidência de
uma manobra ainda sem parada confirmada. A primeira vista estável precisa
confirmar a mesma orientação, o mesmo evento e um único veículo compatível.
O intervalo de parada recomeça com a nova medição. Um giro, uma mudança
de fonte ou uma associação ambígua impedem essa recuperação.

O diagnóstico registra a caixa nas transições de veículo e separa a base
do alvo da área atribuída ao carro. A recuperação foi verificada em testes
do operador. O disparo físico após essa recuperação exige validação em campo.

## Direcionamento por evento na panorâmica — 27/12/2026

O perfil pode indicar áreas para apontamento direto. O operador verifica
a base do sujeito e usa a posição atual localizada na panorâmica como
origem. A decisão e a execução precisam concordar sobre essa posição.
O giro direto reaproveita o planejador da panorâmica ao vivo e dispensa
uma leitura diagnóstica adicional da posição antes da saída. O controle
de posse, a parada e a identificação da captura continuam obrigatórios.
A aproximação por preset preserva a lente. O catálogo continua válido
quando apenas a revisão do recorte muda e o recorte e a geometria permanecem
iguais. Uma mudança real continua exigindo nova validação.

Uma janela estável depois de uma perda de correspondências pode solicitar
parada se a origem e o deslocamento forem verificáveis. O operador mede a
posição com a câmera parada. Na ida direta, a aproximação pode terminar
perto do preset e iniciar o ajuste fino. A chegada ainda exige centralização
no alvo solicitado. Ao esgotar o prazo de ida, o operador bloqueia novos
comandos de ida e reserva tempo para concluir a leitura da parada em curso.

A Guarda salva é o destino do retorno, inclusive depois de manter o
enquadramento de um evento. As duas lentes são comparadas com as referências
salvas no retorno. Um evento real confirmou a saída automática de outra
posição, a aproximação por preset, dois ajustes contínuos e o retorno à
Guarda. O zoom registrou o deslocamento. A validação da presença do alvo
na foto excedeu o prazo de dez segundos e continua pendente.

Se a observação vencer antes da reserva do primeiro comando de uma ida
direta, uma nova imagem válida pode reativar o plano da ocorrência ainda
aberta. O controlador resolve o destino novamente. A recuperação foi
verificada em testes automatizados e aguarda confirmação em campo.

Se o transporte vetar o primeiro preset antes do envio, a reserva continua
contabilizada. Com a parada confirmada e o recibo da mesma sessão, o
operador registra o veto sem exigir uma volta à Guarda. Quando a evidência
vence nessa etapa, uma nova observação pode solicitar outra saída após o
intervalo configurado. O mesmo erro após envio ou sem confirmação de parada
continua exigindo recuperação. A distinção foi verificada em testes
automatizados e aguarda validação física.

Um ponto fora das áreas autorizadas não ganha permissão pela proximidade
com um veículo. A qualificação por amostras continua separada.

Em giros longos, a origem e o destino podem não compartilhar detalhes.
Quando falta uma medida direta entre as imagens, um preset com transição
observada e destino confirmado permite medir a separação angular entre
as duas vistas localizadas. Uma imagem estacionária continua vetando
a chegada. Se o quadro estiver envelhecendo, o navegador mede novamente
o destino parado antes de combinar as lentes, sem outro comando de ida.

O ensaio físico por API confirmou ida, marcador no zoom e retorno em dois
destinos. O maior giro mediu cerca de 40 graus. A validação geométrica do
marcador não comprova identificação do sujeito, cobertura de toda a rua
ou disparo autônomo a tempo de atender um evento breve.

## Recuperação da localização no estacionamento e alinhamento do zoom — 27/12/2026

Quando faltam correspondências na panorâmica, o estacionamento limita a
repetição da busca na mesma vista estável. A espera começa ao terminar a
tentativa, usa o prazo da evidência e dobra na repetição, até 2,5 segundos.
A troca de captura, geração, época de movimento ou geometria inicia outra
avaliação. O primeiro quadro após movimento também pode localizar de novo.
Uma referência relativa só preserva continuidade. Sem medição suficiente,
o operador informa `panorama_visual_retry_deferred` e não autoriza o motor.
O clique na panorâmica e o filtro por área não herdam essa espera.

Se faltar apoio espacial mesmo após o ajuste de contraste entre lentes,
o cálculo pode extrair descritores da teleobjetiva em escala menor.
O ajuste e a validação independente continuam em pixels nativos. Nenhum
limiar de retorno, tempo de validade ou limite de erro foi ampliado.

O ensaio físico da Frente confirmou deslocamento, imagem de destino e
retorno pelas duas lentes. O teste de redução da taxa em repouso exigiu
trocar o leitor na abertura da navegação e invalidou a identidade da captura.
O piloto manteve a taxa de navegação na fonte e o redutor antes da detecção.
Esta validação é local aos pontos medidos. A cobertura da panorâmica e a
seleção automática de eventos na rua exigem evidências próprias.

### Direcionamento por área de evento

O perfil de atenção pode optar por `event_focus.direct_area_ids`. A lista
vazia conserva o comportamento de qualificação por destino. Com a lista
preenchida, a área do evento e a base observada do alvo precisam estar
entre as áreas permitidas. A câmera precisa de Guarda com preset, vínculo
qualificado e política de eventos vigente. A posição de destino usa o
centro da detecção atual corrigido pelo alinhamento entre as lentes.
O ganho fotográfico e a repetição prévia naquele destino deixam de ser
pré-condições de saída. Um alvo já no centro dispensa o giro.

No estacionamento com área de contingência habilitada, uma pose esférica
direta e validada permite projetar a base sem apoio local se a margem
completa de 32 pixels couber na cobertura e na área de contingência.
A vista relativa continua limitada à continuidade. A comparação de cena
distribuída entre as mesmas capturas pode ser reutilizada na renovação
do quadro parado. O apoio restrito a um comando não serve para esse fim.

A navegação compartilha o planejador de aproximação da panorâmica.
O giro direto não produz amostras de calibração. A volta exige o preset
de Guarda. Confirmar o deslocamento não confirma fotografia ou chegada.
Na Frente, em 27/12, houve deslocamento e retorno no ensaio de um ponto
fora das marcas. Os quatro comandos de ida se esgotaram antes da
confirmação de chegada. A validação automática ponta a ponta segue aberta.

### Presets e correção na atenção óptica

A qualificação angular por ponto permanece restrita à região ensaiada.
Para um alvo sem interpolação válida, o operador pode escolher uma tomada
fixa já qualificada. Avalia a caixa atual nas três chegadas reais do
mesmo preset, exige ganho de cobertura e melhor centralização mesmo na
pior medição e repete a decisão antes da saída. O destino é a marca
testada. As observações do evento continuam sendo as do alvo original.

O refinamento automático admite no máximo uma correção após a chamada
confirmada do preset. Requer uma segunda série independente de três
ensaios de pulsos com resposta bidirecional, na mesma configuração e
com chegada à posição efetivamente observada. A chamada nativa continua
invalidando a resposta anterior. A navegação verifica a parada, reserva
o comando e conserva a capacidade de retornar. Ensaios mistos não geram
provas de calibração. Em bancada, verificaram-se a chegada com um pulso
e o retorno quando o pulso não bastou. A validação física de um preset
não certifica a resposta a pulsos.

## Manobra de um carro já estacionado — 26/12/2026

Uma segunda parada na mesma área pode ser uma pausa durante a saída.
O operador registra `same_space_reposition` quando a trilha medida de um
carro já estacionado permanece na mesma vista e a caixa original e cada
caixa posterior continuam contendo o centro uma da outra até a nova
confirmação de parada. Nesse caso a manobra não dispara outra chegada.
A avaliação de pessoas próximas continua ativa.

A regra exige a mesma revisão de área e medições contínuas. Outra área,
uma primeira chegada ou um deslocamento que livra o espaço anterior seguem
a avaliação normal. O teste com a trajetória aproximada não comprova
a resposta física do motor.

## Continuidade de carros em uma vista estável — 26/12/2026

Na ausência de uma posição calibrada, uma medição abaixo do limiar pode
impedir o descarte imediato da ocupação de um carro já parado. A trilha
precisa ser a mesma, com uma nova medição direta na mesma geração de
captura, posição compatível na panorâmica e evidência anterior ainda válida.

A leitura fraca não acrescenta tempo observado, não confirma a presença e
não aciona o PTZ. A retomada depende de medições aceitas, correspondência
única e uma nova janela de parada. A ocupação recupera a hora original sem
disparar uma nova chegada. A verificação física da retomada segue pendente.

## Escolha de preset para a ampliação atual — 26/12/2026

Ao apontar para uma coordenada, a navegação compartilhada da panorâmica
e dos eventos consulta a ampliação atual antes de ordenar os destinos com
posição óptica nativa. Ela registra quantos descartou por incompatibilidade.
Um preset de outra ampliação podia ganhar pela proximidade e depois
bloquear a viagem na verificação física.

A escolha explícita de um preset continua vinculada ao ponto e à revisão
solicitados. A câmera verifica a compatibilidade novamente antes do comando.
Se a telemetria necessária falhar, a operação para. A chegada ainda depende
de evidência visual.

## Preparo da ida e prazo da parada — 26/12/2026

Quando as visitas qualificadas indicam uma ida por pulso e uma volta por
preset, o navegador consulta os limites de movimento contínuo enquanto
abre a lente passiva. A leitura de repouso aguarda o fim dessa consulta
para evitar disputa pelo dispositivo. A indicação fica no plano interno. Antes
do comando, o par de imagens em repouso ainda precisa confirmar a escolha
e a qualificação. Viagens diretas por preset mantêm a descoberta sob demanda.

O controlador usa um prazo monotônico para a parada do movimento contínuo.
O tempo de registro do recibo e a espera para executar a tarefa de parada
consomem o saldo do pulso. O envio continua serializado e depende da mesma
posse do dispositivo. Atrasos da câmera e da rede ainda podem exceder a
duração pedida. O enquadramento depende de verificação visual independente.

## Medidas da Guarda e do pulso — 26/12/2026

A visita registra a distância projetada até o preset de Guarda na ampla,
o fator de ampliação, o erro estimado no zoom e o limite aplicado. A
projeção fica disponível mesmo se a preparação recusar a saída. A prova
de retorno continua dependendo das imagens das duas lentes.

O registro do comando contínuo aceito mostra o tempo descontado do pulso,
a origem desse tempo e o saldo até solicitar a parada. O controlador usa
o tempo total se a medição do transporte estiver ausente ou for inválida.
Na parada automática registra também os tempos disponíveis de resolução,
espera por exclusividade e transporte. Essas medidas ajudam a diagnosticar
pulsos curtos. A duração física requer observação independente.

## Resolução do pulso inicial — 26/12/2026

Se a duração calculada for menor que o pulso mínimo, o navegador estima o
deslocamento desse pulso com a resposta observada e o tempo de partida.
O mesmo critério vale na partida e no ajuste visual. O pulso precisa caber
no limite disponível, reduzir a distância e preservar o sentido do erro
projetado. Se falhar, o navegador sinaliza resolução insuficiente antes
de comandar o motor. Os testes cobrem a decisão. A qualificação física
continua dependendo do enquadramento e do retorno medidos nas duas lentes.

## Repouso antes de sair da Guarda — 26/12/2026

Durante o preparo do preset de retorno, uma leitura de estado que expira pode
ser seguida de novas leituras sob a mesma posse e época. A câmera precisa
voltar a comprovar repouso. Uma segunda expiração, movimento ou perda de
controle encerra o preparo. Antes de partir, o navegador compara um quadro
novo com a Guarda, inclusive quando o destino usa pulsos. Uma leitura de
estado nunca reenvia uma ordem física.

## Alinhamento das lentes após mudança de Guarda — 26/12/2026

Quando há correspondências suficientes entre as lentes, mas faltam pontos
para ajustar ou validar a transformação, a segunda tentativa distribui o
orçamento de descritores por uma grade de 3 × 3 em cada imagem. O mesmo vale
quando os pontos de ajuste se concentram numa faixa da imagem.
A busca e o ajuste continuam globais, com validação em blocos independentes.
As demais falhas de alinhamento mantêm a segunda tentativa por contraste local.
A grade atua na correspondência entre lentes, sem novas inferências de objetos.

A mesma posição nativa de pan pode corresponder a quadros diferentes após uma
viagem. A validação de um ponto na ampla não certifica o retorno óptico na
teleobjetiva. O contador local de movimentos também pode permanecer inalterado
quando muda a direção observada na panorâmica. Antes de usar a qualificação
de uma Guarda, conferir a vista e a posição óptica da lente atual.

O diagnóstico de estacionamento inclui em `observed_subjects` os carros
medidos no quadro mesmo sem evento candidato. Isso permite comparar ocupações
antes e depois da viagem. A repetição do identificador nas extremidades do
percurso não comprova que o veículo permaneceu visível durante o giro.

## Apontamento óptico por evento — 25/12/2026

O arquivo local `runtime/cameras/ptz-motion.jsonl` registra pedidos,
resultados, paradas, observações ONVIF e etapas da visita óptica. A rotação
mantém o arquivo atual e até três anteriores de 2 MiB cada. A escrita
ocorre em segundo plano. `dropped_before` indica registros descartados
antes do próximo registro aceito pela fila.

Use `instance` e `camera_id` para separar execuções. `operation_ref`
liga a visita aos comandos e `command_ref` liga pedido e resultado.
O campo `epoch` conta mudanças de controle do motor, inclusive paradas.
Um aceite não confirma deslocamento. A comparação visual usa vistas
estáveis reconhecidas na mesma panorâmica. Uma lacuna ou troca de
captura limita a atribuição. O campo `relation` em `view_changed`
distingue contador mantido, contador alterado e perda de continuidade.

Na API de controle manual, `authentication` registra o tipo de acesso.
O cliente pode informar `X-Toposync-PTZ-Client: assisted`. Essa declaração
não autentica o autor e não muda permissões. Uma mudança observada sem
comando local pode vir do aplicativo da câmera, de automação nativa
ou de outro controlador. Nenhum desses indícios redefine a Guarda.

Com uma Guarda preparada, a visita óptica usa o seletor da panorâmica
para avaliar presets de ida com a mesma ampliação verificada. A consulta
do repouso continua durante a captura e a primeira localização. A rota
compara a origem com a imagem imediatamente anterior ao comando e mede
a chegada em uma nova imagem parada.

O ensaio pode avaliar uma aproximação com até um pulso de ajuste.
Esse percurso misto não qualifica o movimento automático. A chamada
direta por evento exige provas independentes da mesma combinação de
Guarda e destino, além dos requisitos de cobertura e tempo. Mudar o
preset ou a revisão invalida a escolha. Percursos já qualificados por
pulsos conservam esse método. A seleção de uma rota ou o aceite do
comando não comprovam o enquadramento na teleobjetiva.

A validação física demonstrou chegada a uma marca fixa pelo preset.
O retorno pelo preset da Guarda deixou um desvio acima do limite na
teleobjetiva, apesar da posição nativa coincidir. A recuperação assistida
não qualifica a rota para eventos. O registro da volta preserva a medida
do desvio, a sobreposição e a tolerância mesmo se a imagem for recusada.

A escolha automática de uma referência ignora presets cujo centro já
está dentro da tolerância da vista de partida. Uma chamada explícita
continua disponível. O navegador mede o alvo na imagem em repouso.
O apontamento óptico registra as medições da teleobjetiva também
quando a validação visual do alvo falha, sem alterar o zoom da câmera.
Esses critérios não comprovam deslocamento nem chegada física.

A teleobjetiva começa a decodificar durante a estabilização da ampla.
Cada par continua sujeito à verificação de identidade e idade. Se a
primeira imagem vencer durante a confirmação de repouso, o navegador
pode renovar a imagem uma vez antes da partida. Confere a continuidade
da captura, compara a vista e mede o alvo novamente. Mudança de posição,
de geração ou de controle impede a partida.

No apontamento por evento, a leitura da posição e o preparo da imagem
em repouso precedem a conferência final do vínculo e do alvo. O navegador
revalida o alvo na reserva e no envio do primeiro pulso. A preparação
não renova a validade da detecção nem o prazo para obter a foto.

O painel de atenção mostra os ciclos válidos por vínculo. Uma chegada
com retorno confirmado pode ficar fora da contagem por ter demorado
demais. O modo de observação registra as decisões sem enviar comandos.
A qualificação de um conjunto de pontos não comprova a cobertura da rua
inteira, a transferência em outra vista ou a qualidade de uma foto de
evento.

A opção `allow_boundary_fallback` do estacionamento óptico aceita a
área geral somente quando ela contém toda a faixa de erro e existe
uma única área primária incerta. A classificação estrita continua
sendo o padrão. A falta de referências visuais, áreas primárias em
conflito e bases cortadas continuam impedindo a seleção.

## Cobertura lateral e áreas — 25/12/2026

`supplemental_coverage_counts` mede quantas fotografias suplementares
distintas projetam cada ponto na grade da panorâmica. Usa o mesmo recorte
óptico e as exclusões de sobreposição fixa da reconstrução. Preserva a
costura, a máscara de cobertura em uso e os traços das áreas. O resultado
serve à revisão de uma candidata. Duas fotos podem apontar para a mesma
vista e compartilhar o mesmo erro de calibração.

Na Frente, as duas fotos suplementares coincidiam em 295.457 posições
além da cobertura antiga. Nenhuma pertencia às áreas desenhadas.
Na bancada, ampliar a área de menor prioridade somente no trecho visível
da rua permitiu classificar seis bases antes sem cobertura. A passagem
real reproduzida não abriu evento. Simular a parada no trecho abriu uma
única ocupação. Mostrar o carro já parado desde o início não gerou chegada.
O teste não qualifica transferência para a teleobjetiva ou retorno físico.
O mapa ativo e suas áreas permanecem inalterados.

## Registro de fotografia adicional — 25/12/2026

`PanoramaLocalizer.with_supplemental_photograph` monta uma candidata
offline com a lente, as áreas de cobertura e as orientações anteriores.
Mantém a validação de posicionamento pendente. O conjunto precisa caber
na busca completa. Fotos originais aprovadas têm precedência e mantêm o
desempate pela margem de enquadramento. Uma foto adicional divergente em
mais de um grau da orientação líder impede o uso da estimativa.

Quando só fotos adicionais passam, elas precisam concordar entre si
dentro de um grau. A primeira aprovada pode ceder lugar à de maior apoio
no treino se esta tiver mais correspondências válidas e erro de treino
no percentil 95 de até oito pixels na escala de análise. A orientação,
o erro de validação e os pontos de apoio vêm sempre da mesma fotografia.

Na bancada da Frente, acrescentar uma referência diurna à da madrugada
sem mudar a escolha deixava 47 de 48 pontos de teste do lado oposto sem
apoio local. A nova escolha recuperou 11 deles em oito imagens independentes
da referência. Os 32 pontos da área da frente mantiveram a classificação.
Dois pontos antes classificados fora das áreas ficaram sem apoio. Esses
pontos de teste medem a cobertura local e não representam veículos.
Em seis imagens adicionais, um ponto da frente perdeu apoio. A troca
da referência diurna por outra de sol mais alto recuperou esse ponto.
Com essa última candidata, em 16 imagens diferentes da referência na
mesma vista, houve apoio em 64 de 64 pontos da frente, 62 de 64 do
norte e 30 de 32 do sul. Falta verificar outras vistas e condições de luz.
O experimento não altera a Guarda, as áreas ou a panorâmica em operação.

Na Frente, as referências lateral e de transição de luz preservaram as
classificações das três vistas de controle reconhecidas pelo original e
localizaram outras quatro. A máscara original continuou a delimitar as
áreas. Em reprodução de 30 imagens com detecção, associação e avaliação
de estacionamento, 20 quadros produziram uma decisão em até 1,00 s após
a entrega da imagem decodificada. O teste usou uma fonte local de ensaio
com estado estável simulado. Aquisição, filas do serviço, disparo físico,
continuidade após giro e retorno à Guarda seguem sem validação nessa
candidata. O mapa em operação permanece inalterado.

O operador de estacionamento relata na saída de observações o motivo da
recusa e a idade da evidência quando um quadro completo falha na localização.
Essa recusa não seleciona um alvo nem reutiliza decisões da vista anterior.

A reconstrução local pode estimar a orientação de uma nova fotografia
mantendo fixas a lente e as rotações das referências originais.
`estimate_extension_rotation` requer sobreposição com pelo menos duas
referências distintas e mede o erro nos dois sentidos em pontos reservados.
O cálculo é offline e não altera o artefato, as áreas ou o motor.

Em uma foto lateral da Frente, o percentil 95 do erro de validação foi
2,88 pixels na largura de análise de 960. Em reprodução, manter a
prioridade das referências originais e usar a foto adicional para ampliar
a busca preservou 5.609 classificações internas em 16 vistas. Outras quatro
vistas foram localizadas somente com a ampliação. Essa medição inicial
usou uma máscara ampliada experimental. A candidata de referência
suplementar descrita acima conserva a máscara original.

## Escolha de referência em vistas sobrepostas — 25/12/2026

Quando todas as fotos aprovadas concordam a até um grau com a orientação
mais votada, o localizador compara a distância do centro da vista atual à
borda mais próxima de cada foto. Divide essa margem pelo percentil 95 do
erro de ajuste, com mínimo de um pixel no denominador. Assim uma imagem
mais central pode perder para uma referência mais precisa. A comparação
exige que a líder e a alternativa respeitem o limite de oito pixels no
ajuste. Se a líder ultrapassar esse limite, prevalece a votação entre as
fotos aprovadas. Os pontos de validação ficam fora desse cálculo.
A rotação e o suporte local vêm da mesma foto. Em caso de discordância,
continuam valendo a comparação por número de correspondências e o veto
por ambiguidade.

Em uma vista real de permanência, a candidata ampliada reduziu o erro de
validação no percentil 95 de 6,80 para 2,41 pixels. Das 316 bases simuladas
que a panorâmica anterior atribuía às áreas nessa vista, a candidata
recusou 8 após a alteração, ante 177 antes. Nenhuma decisão conclusiva
comum mudou de área nessa grade. Em uma segunda vista, a margem
geométrica sozinha escolhia um ajuste com erro de validação de 7,76 pixels.
Com o peso pelo erro de ajuste, o erro de validação caiu para 1,76 pixel.
O resultado mede a localização em reprodução. A transferência de áreas
e o ciclo físico com a panorâmica ampliada ainda precisam de validação
antes da troca do mapa.

Em outra série de sete vistas comparáveis, uma referência sem margem
confiável perdia automaticamente para qualquer alternativa. Preservar a
votação nesse caso recuperou 66 bases simuladas. Restaram 67 recusas em
uma vista de retorno na qual só uma foto passou na validação. Adicionar
uma foto central à reconstrução melhorou essa vista, mas introduziu
perdas em outras. O mapa e as áreas do piloto permanecem inalterados.

## Projeção lateral de áreas — 25/12/2026

Na árvore local de `feat/percursos-atencao-ptz`, as áreas e os cliques na
panorâmica passaram a usar a mesma inversão da distorção da lente calibrada.
Cada pixel precisa voltar à sua posição de origem. Uma inversão inválida
perde suporte individualmente. A projeção plana permanece igual.

Na reprodução de duas vistas da Guarda, as quatro máscaras encontraram
suporte em pelo menos duas fotos comuns às reconstruções. A área norte
passou de 87,5% para 100% de visibilidade geométrica estimada. Apenas cerca
de 13,4% da área sul está dentro da vista escolhida. O suporte das máscaras
na reconstrução candidata não certifica detecção, promoção da panorâmica,
posicionamento do motor ou retorno automático. O piloto segue no mapa ativo.

## Guarda por ponto preparado e limite lateral — 24/12/2026

Na árvore local de `feat/percursos-atencao-ptz` sobre `f3555395`, o vínculo
óptico pode indicar um ponto de Guarda preparado na própria panorâmica.
A visita verifica o ponto, sua revisão, o preset e a vista inicial. A volta
usa a navegação por referência e exige confirmação nas duas lentes. Uma
volta por preset não fornece amostras de velocidade por pulsos. O fluxo
sem ponto preparado mantém a volta por pulsos.

Na Frente, as cinco imagens originais variavam sobretudo em inclinação.
Uma nova vista à esquerda não foi localizada no mapa ativo. A reconstrução
local com uma sexta foto reconheceu outro quadro nessa vista e o quadro
após a volta. Ainda falta validar a cobertura das áreas em uma revisão
publicável e qualificar o vínculo nessa geometria.

No ensaio supervisionado das 23h, um pulso manual e a volta por preset
temporário foram confirmados nas duas lentes. A comparação direta dos
quadros de zoom reduziu o erro de um marco de 163 para 15 pixels. O teste
valida a manobra manual. O ciclo integrado com ponto preparado e disparo
por evento ainda precisa de comprovação física.

## Foco em um evento mapeado na Frente — 24/12/2026

Na árvore local de `feat/percursos-atencao-ptz` sobre `f3555395`, o fluxo pode
marcar uma ocorrência na panorâmica da fonte e manter o mesmo enquadramento
até o fim do interesse. A navegação usa a geometria e a revisão da fonte.
Atenção PTZ conserva a Guarda durante a sessão e cede o controle a quem
movimentar a câmera manualmente. Uma volta incerta exige recuperação.

O teste de integração com motor simulado confirmou ida, foto, permanência e
volta. No Mac, em ensaio autorizado ao marco fixo das 21h48, a Frente chegou
ao ponto no zoom em 7,88 s. A ampla aceitou a volta e a teleobjetiva recusou.
A reposição por preset restaurou a leitura de pan 1347 e a referência das
duas lentes. O ensaio não comprova uma chegada de veículo.

Na comparação manual das 22h04 pelo clique da panorâmica ao vivo, o desvio
projetado do marco no zoom caiu de 152 para 23 pixels com uma ordem e
permaneceu em 22 pixels após 35 s. A volta foi assistida. Em outro marco,
às 22h06, a foto levou 29,94 s e o retorno por pulsos passou da Guarda.
A mesma leitura nativa de 1347 apresentou erros visuais de 13,78 e 0,09
pixels no zoom conforme o lado de aproximação ao preset. A segunda volta
foi conferida nas duas lentes e a aplicação encerrou a recuperação. Medir
a repetibilidade por sentido antes de escolher uma aproximação automática.

O perfil por evento tem qualificação própria. Falta comprovar os percursos
por sentido a partir da Guarda atual, começando pela vaga do lado da casa,
e fechar o ciclo com um evento real. A panorâmica existente foi preservada.
Nenhuma região lateral ou inferior recebeu aprovação de cobertura nesta etapa.

## Recuperação após mudança de vista — 24/12/2026

Quando a localização convencional não encontra uma solução e a imagem tem
resolução suficiente, a ampla pode fazer uma tentativa independente a 1.280
pixels de largura. As correspondências voltam à grade de análise de 960 pixels
antes da validação. A tentativa preserva a rejeição de ambiguidades, a exigência
de apoio espacial e o limite de erro nos pontos de controle independentes.

A transferência entre ampla e teleobjetiva usa a mesma normalização RootSIFT
na busca de correspondências. Um alinhamento válido permite avaliar o quadro.
A cobertura das áreas e o retorno físico à Guarda dependem de provas próprias.

## Mira por ponto na panorâmica da fonte — 23/12/2026

A opção **Ponto na panorâmica da fonte** em Atenção PTZ usa a panorâmica ativa da
câmera, as áreas do operador de estacionamento e uma fonte de zoom da mesma cabeça.
Os perfis existentes mantêm o comportamento anterior. Uma relação observada entre
pessoa e carro pode continuar registrada enquanto falta a confirmação da área.
Somente candidatos com área comprovada disputam a visita.

Na panorâmica ao vivo, **Testar ponto na panorâmica** permite vincular as lentes,
selecionar um marco imóvel e confirmar uma ida e volta acompanhada no zoom.
O primeiro ensaio estabelece a referência da Guarda. Para usar o vínculo em eventos,
selecione o fluxo de estacionamento óptico ao criá-lo. A qualificação inicial requer
três ciclos válidos em cada um de pelo menos três marcos distintos. A cobertura
autorizada depende do sentido, do intervalo ensaiado, do erro e do tempo medido.
Uma nova Guarda exige outra qualificação. Uma pausa continua valendo.

A visita compara a imagem em repouso com a previsão no destino. Com enquadramento
suficiente, a captura usa o zoom parado. A saída exige imagem original confirmada,
ponto coberto e ganho previsto. Uma associação ambígua no zoom preserva o original.
Se a volta ficar incerta, a próxima saída aguarda verificação da Guarda nas duas
lentes e conferência da operação pendente. A verificação não aciona o motor.

A bancada com controle simulado comprovou ida, captura, retorno e recuperação.
Nos pares arquivados do portão, a comparação separou as três vistas de destino das
três origens e dos três retornos. Continuam pendentes a qualificação física por ponto,
a conferência em luz diferente e a foto de um alvo natural. A faixa inferior junto
às vagas e os extremos ainda exigem comprovação própria de cobertura e apoio.

## Percursos de atenção por evento — 23/12/2026

O ensaio de percurso registra a Guarda, o destino e o retorno nas duas lentes.
Cada ligação pertence a uma revisão do mapa, dos pontos e do percurso. A aprovação
exige dez ciclos consecutivos válidos e conferência visual do ganho no zoom.
Uma mudança de Guarda invalida o uso da ligação anterior até nova conferência.

A atenção por evento usa o mesmo executor de ida e volta dos ensaios.
Antes da partida, confere a imagem original, a posição de origem, a cobertura
do alvo e o tempo disponível. Se o usuário assumir o controle, a automação
descarta a fila. Uma posição final incerta bloqueia outra partida.

Os testes locais cobrem o controle simulado e o alinhamento com pares gravados.
Continuam pendentes a medição física de cada percurso, a cobertura das laterais
e da parte inferior e a confirmação do participante na foto automática.
Uma reconstrução pronta, por si só, não comprova nenhuma dessas condições.

## Persistência de movimento e retomada local — 22/12/2026

A sessão de movimento vincula alvo, geração de vídeo e resultado do comando.
As atualizações de velocidade reservam orçamento antes do envio e conferem
novamente posse, alvo, geração e validade da observação depois da gravação.
O limite de 350 ms continua valendo para essas atualizações. O tempo gasto
esperando o disco entra no prazo.

A gravação de progresso usa cópia independente e ordem por destino. Cancelar
libera a parada enquanto uma gravação iniciada termina. Perda da confirmação
de movimento ou falha de gravação bloqueia outro movimento automático.
Confira o estado do controlador, a posição observada e o armazenamento antes
de iniciar nova aquisição. Uma captura parcial ainda pode ser aproveitável.

A validação desta alteração é local, com vídeo e controle simulados. Ela não
certifica cobertura lateral ou inferior, reconstrução física, retorno ou
calibração. O par histórico negativo continua indisponível. O ensaio físico
depende de autorização separada e segue as seções 5 e 6 do contrato de entrega.

## Captura lateral e retomada da varredura — 23/12/2026

Na Frente, as cinco imagens da captura parcial pertenciam à mesma coluna.
A observação da parada terminou antes do primeiro giro lateral. Todas as
imagens entraram na reconstrução. O teste de estabilização tardia passou
com uma única janela de observação, sem repetir a ordem de movimento.

Na retomada, a leitura de referências relativas usa a pasta da própria
varredura e rejeita arquivos ausentes ou externos. As referências de
transição mantêm a conferência do hash. O retorno simulado com a referência
relativa passou. Esse ajuste é independente da interrupção da captura.

Uma reconstrução experimental com vistas adicionais recuperou a localização
à esquerda em gravações diurnas. As imagens misturam horários e incluem
quadros em movimento. O mapa ativo foi preservado. Faltam uma varredura
física com paradas verificadas nos dois sentidos, a prova de cobertura
das áreas e a confirmação do retorno nas duas lentes antes de substituir
a referência.

## Localização após reposicionamento manual — 23/12/2026

Na base `57ea6621`, o localizador pode usar apenas modelos contextuais já
instalados e verificados. A opção `allow_model_download=False` acompanha
a referência mascarada e as mudanças de resolução. Se os pesos faltarem,
a consulta local termina sem abrir uma conexão. Os demais clientes conservam
a política de aquisição anterior.

Os testes de localização e de modelos passaram. Na Frente, uma vista
reposicionada que as correspondências convencionais não localizaram voltou
a ser reconhecida com o modelo contextual. A geometria ainda precisa de apoio
visual na base da detecção em cada área. A localização por si só não aprova
cobertura da rua, enquadramento no zoom ou retorno físico. A próxima
verificação é a ida e a volta a uma vista temporária durante o piloto
autorizado, com confirmação nas duas lentes. A política de escolha do
piloto continua externa ao produto.

## Ensaio supervisionado de um percurso PTZ — 22/12/2026

No mapeamento panorâmico ativo, o operador pode escolher dois pontos
preparados com presets distintos, marcar um setor na planta e iniciar um
ciclo por vez. É preciso conferir as posições manualmente e desativar o
rastreamento da câmera antes do ensaio. O percurso preserva o zoom e usa
um comando para a ida e outro para a volta, sem ajustes por pulsos.

A câmera deve começar em repouso. Cada tomada exige uma vista parada
localizada na mesma fonte e um erro de até 12 pixels na largura de análise
de 960. A vista do setor deve cobrir os vértices marcados, ser distinguível
da guarda e chegar em menos de nove segundos desde o início do teste.
Depois da parada final, a volta também exige comparação com a imagem
inicial. Uma interrupção conserva a referência de recuperação. Quando a
volta já tiver sido solicitada, só é possível conferir a imagem sem girar.

A confirmação de cobertura exige dez ciclos consecutivos da mesma rota
e revisão das fotos pelo operador. A aprovação é específica desse percurso.
Ela não habilita movimentos por evento nem substitui a qualificação geral
do mapa.

### Comparação com a teleobjetiva

O ensaio e a Panorâmica ao vivo consultam as mesmas fontes de zoom do
dispositivo. O operador pode comparar as fotos da ampla e da teleobjetiva
na partida, no setor e na volta. A volta também deve coincidir com a
telefoto de partida. Uma falha de captura no setor preserva a volta segura
quando a parada e a localização da ampla estão confirmadas. A aprovação
com zoom exige revisão explícita da cobertura e do ganho de detalhe.

Uma tomada anterior revisada permite procurar uma foto antecipada. Só se
aproveita essa foto após confirmar a ampla parada e comparar a candidata
com um novo quadro do zoom. Os tempos se referem à observação local.
A identidade visual do setor não comprova a presença de uma pessoa.

Sem um par revisado, a primeira partida da série de acertos conservada
serve para conferir a Guarda nas duas pontas das viagens seguintes.
Assim, pequenas diferenças entre viagens não escondem um desvio acumulado.
Essa comparação não habilita a tomada antecipada. A abertura do leitor
de zoom ocorre durante a conferência da ampla, mas o quadro de partida
deve ser posterior à confirmação da ampla. A simultaneidade e a limpeza
em caso de interrupção foram verificadas em simulação.

### Verificação física da Frente no Mac

Os arquivos da referência cadastrada estavam ausentes. Uma nova captura
regional reuniu cinco vistas conectadas. A reconstrução passou na avaliação
geométrica com erro de 1,24 pixel no percentil 95 das observações reservadas
em largura 960. A cobertura é parcial. O eixo horizontal indicava repouso
mesmo com a inclinação incorreta. O retorno solicitado separadamente foi
confirmado pelas duas lentes. Após remontar a partir dos originais, a
Panorâmica ao vivo localizou a vista atual. Guarda e Carros passaram pelo
reconhecimento físico de presets.

A reprodução no navegador usou o modelo e a máscara recuperados, duas
fotos reais e controles simulados. As vistas da Guarda e do veículo foram
localizadas. A transição entre o quadro e o fundo perto do portão ainda
apresenta descontinuidade. Verificar essa área com pontos independentes
antes de usá-la como referência de piso.

A primeira visita lateral foi interrompida antes do giro porque a imagem
ainda se estabilizava no fim da janela de três segundos. O próximo ensaio
regional usará a janela normal do scanner, limitada pelo orçamento que
preserva a volta. Os critérios de estabilidade permanecem iguais.

Os percursos de bancada com a câmera real usam o navegador estrito e o
observador de zoom. O mapa da planta ainda aponta para a geometria anterior.
Esses percursos não contam entre os dez ensaios de um setor mapeado.

No último dos quatro percursos iniciais por preset, a candidata surgiu
em 1,98 segundo, a confirmação em 5,81 segundos e o total com preparo foi
12,62 segundos. A vaga estava vazia. Num alvo diferente, o clique livre
na panorâmica esgotou quatro comandos e cortou o veículo. Com oito
comandos, o veículo apareceu inteiro na teleobjetiva e a ampla confirmou
a direção em 26,20 segundos, com erro de 5,27 pixels. Ambos os percursos
excederam o prazo para eventos quando incluído o preparo.

A última volta do clique livre variou 9,51 pixels no zoom em relação à
partida e 28,41 em relação à Guarda anterior aos dois cliques. A reprodução
com as fotos originais rejeitou o desvio acumulado. Após uma volta pelo
lado oposto, a conferência independente contra a Guarda original mediu
1,63 pixel na ampla e 5,97 no zoom. Esse resultado isolado não justifica
um comando adicional automático. O ganho de detalhe com uma pessoa e
o efeito da preparação paralela no tempo físico continuam por verificar.

### Reconhecimento da Guarda à noite e ponto do portão

Uma referência de iluminação alternativa pode complementar a vista de
origem quando faltam correspondências distribuídas. O registro é fixo.
O deslocamento acumulado continua limitado pela origem, mesmo ao comparar
duas vistas noturnas. Uma mudança de posição já medida na vista principal
impede a substituição. Na reprodução local da Frente, a Guarda foi
reconhecida em 144 das 144 amostras, ante cinco com a referência diurna.

O comparador agora extrai as características de cada referência fixa
na criação da vista. A comparação das duas referências com um novo quadro
compartilha apenas a extração desse quadro. Na reprodução intercalada de
15 fotos, a decisão, o deslocamento e o uso da referência alternativa
coincidiram com a versão anterior em todas elas. As cinco vistas fora da
Guarda foram rejeitadas. Nas nove vistas noturnas confirmadas, a mediana
de tempo do comparador passou de 122 para 37 milissegundos no Mac do
ensaio. Essa medição exclui a captura e a detecção de objetos.

No percurso por preset, a perda dos quadros intermediários pode ocultar
um giro rápido. Nesse caso, a câmera precisa ter aceitado o comando,
evidenciar deslocamento na mesma captura e estabilizar no destino
localizado para antecipar o pedido de parada. Se a primeira janela ainda
mostrar deriva, cabe uma segunda dentro do prazo original. A confirmação
de chegada exige nova observação após a parada.

Na reprodução do evento do portão, o zoom em repouso excluía a região
de interesse. A aproximação pelo ponto Carros exigiu dez comandos e
39,80 segundos até a foto. Com um ponto próprio preparado no dispositivo
e a sessão aberta, três ensaios chegaram ao setor e voltaram à Guarda com
um comando por trecho. A última execução conservou uma candidata do zoom
aos 2,34 segundos da decisão e confirmou a foto aos 6,69 segundos. A volta
levou 5,52 segundos e diferiu da partida em 0,05 pixel na ampla e 0,28 no
zoom, na largura de análise de 960 pixels.

Os horários da gravação e do ensaio são distintos. A primeira detecção
terminou 1,01 segundo após a decisão. A projeção indica espaço no quadro,
mas a presença e a qualidade da imagem da pessoa no zoom não foram
verificadas. Os ensaios não certificam cobertura nem habilitam movimento
automático por evento.

## Chegada à Guarda pelo lado oposto — 22/12/2026

Em dois ensaios locais, a volta direta de um setor lateral passou na
verificação da ampla, mas deixou o zoom deslocado 25,78 e 24,71 pixels
em relação à partida. As medições usam uma largura de 960 pixels. A
confirmação do preset e a posição reportada pelo motor foram insuficientes
para confirmar o enquadramento das duas lentes.

Nas duas recuperações supervisionadas, passar por um ponto já calibrado
do lado oposto antes da Guarda reduziu o desvio do zoom para 2,07 e
1,15 pixels. Um percurso completo com essa aproximação terminou a
2,07 pixels na ampla e 8,50 no zoom. Essa rota é experimental e específica
da instalação. A causa mecânica e a repetibilidade ainda estão em avaliação.

Em outro ensaio, a reprodução cronológica de uma detecção acionou o
equipamento real. A confirmação da chegada ocorreu em 6,26 segundos
desde a escolha do alvo e validou um quadro anterior de 2,47 segundos.
A volta diferiu da partida em 0,08 pixel na ampla e 0,35 no zoom.
A gravação original permite projetar a posição do alvo nesse intervalo.
Ainda falta confirmar sua visibilidade em uma captura simultânea.

## Referência, calibração e fluxos — 15/12/2026

A ficha separa a referência salva, a cobertura, a calibração no espaço e a
capacidade de apontar. A prévia e a criação de fluxos usam o mapa ativo da
mesma câmera, fonte, instância e revisão. Uma foto plana de câmera móvel não
habilita a localização ao vivo. Uma revisão vencida ou duas referências
concorrentes impedem recorrer silenciosamente aos pontos antigos. Os pontos
de navegação continuam separados dos pares de calibração.

A calibração no espaço usa apenas a referência salva e a planta. O editor
não pede vistas, comandos de movimento nem geometria métrica de pose.
Consultar os presets na panorâmica é uma leitura. Localizá-los com movimento
é uma ação separada da captura guiada. Pontos estimados continuam sem
verificação e podem ser ocultados sem alterar o mapeamento.

Na comparação de geometria do espaço, dispositivos do Home Assistant e
modelos 3D ficam fora das referências de calibração, inclusive em mapas já
salvos com geometria detalhada. A câmera, a estrutura, os decalques e a
panorâmica continuam sujeitos à validação. Um rascunho vazio inicial da
mesma panorâmica não oculta o mapa ativo. Ao detectar uma mudança de
geometria, o editor mostra os pares salvos antes de iniciar outro mapa.

Quando uma operação de navegação deixa um retorno pendente, o mapeamento
encaminha o usuário à panorâmica da fonte. A recuperação usa a referência
da própria operação e exige confirmação antes de mover a câmera.

Os ensaios locais de `test_camera_pipeline_presets.py` reproduziram a recusa
de uma receita após ativar um mapa exclusivamente por foto fixa. Com a
correção, quatro pares aceitos pelo serviço permitem gerar a prévia e salvar
o fluxo desativado. Uma fonte diferente, uma revisão incompatível e uma
mudança do mapa durante a preparação do modelo são recusadas.

O Playwright usou somente câmeras simuladas. Os cenários de
`source-panorama.spec.js`, `panorama-mapping.spec.js` e
`navigable-viewport.spec.js` verificaram a comparação de imagens, cobertura
parcial, zoom, recorte, teclado, toque, troca de câmera e fonte, retorno ao
rascunho e recuperação de erro de gravação. O editor de geometria métrica
foi acessado pela opção espacial de pose e gestos com oito pares por teclado.
Esses ensaios não comprovam cobertura real, precisão física, capacidade de
movimento nem retorno à posição original. Não houve nova aquisição física.

## Publicação no Windows — 14/12/2026

Se o Windows bloquear a troca de pasta de uma referência já verificada,
a publicação tenta novamente por até 775 milissegundos de espera acumulada.
O destino precisa continuar livre. A falha persistente interrompe a publicação.
A operação não solicita outra captura nem envia comandos de movimento.
Uma foto de enquadramento fixo continua sem comprovar cobertura panorâmica.

## Vínculo de controle em fontes RTSP retransmitidas — 09/12/2026

A fonte RTSP pode conservar o endereço do retransmissor e usar o perfil ONVIF
da câmera que produz aquela imagem. Em uma câmera com vários perfis de movimento,
a pré-verificação pede o vínculo antes de criar a captura. Uma falha ao listar
presets tem diagnóstico próprio. A confirmação do retorno continua sendo uma
etapa posterior da aquisição.

## Navegação independente do vídeo do navegador — 07/11/2026

O vídeo apresentado no navegador orienta a sobreposição, mas não é pré-requisito
para enviar um destino. O executor captura e observa a câmera sob seu próprio
controle. Perda ou troca do transporte de reprodução não cancela essa observação;
cancelamento explícito, troca de alvo, perda de posse e parada incerta continuam
valendo. Uma localização anterior do navegador não autoriza pulsos mecânicos.

O atalho de preset encerra com chamada nativa e parada observada, sem exigir
localização visual nem fazer refinamento. Esse resultado não certifica alinhamento
ou centralização. O clique livre continua exigindo geometria fresca para corrigir;
quando a partida não pode ser localizada, uma referência nativa preparada pode
recuperar a vista, antes de nova localização e ajuste. Ambiguidade visual não é
convertida em autorização. Metadados demorados exigem renovar a observação parada,
sem estender o prazo de validade da imagem anterior.

A reprodução alternativa JSMpeg entrega seus quadros decodificados ao consumidor
com identidade própria. A API anuncia a resolução efetiva desse transporte,
calculada pelo mesmo redimensionamento do produtor; resolução divergente não
qualifica o recorte óptico. A validação física noturna da Frente inclui presets,
troca de destino e clique livre com refinamento. Chuva e reconhecimento insuficiente
continuam limitando a sobreposição e a precisão visual; não representam aprovação
de todos os pontos nem de cobertura panorâmica.

## Consumidores de pontos e interesse fixo — validação de software

A panorâmica ao vivo e a atenção consomem o catálogo canônico de pontos preparados.
Marcadores discretos representam o centro nativo observado acima da imagem
sobreposta. Seu acionamento chama somente o preset; a localização da imagem não
provoca refinamento mecânico. Clique livre e ocorrência fixa aproveitam a posição
atual ou uma referência vantajosa e refinam apenas o destino final pelo navegador
compartilhado. Coordenadas absolutas arbitrárias exigem conversão qualificada;
pontos absolutos preparados não equivalem a essa conversão.

A atenção fixa mantém a região admitida mesmo recebendo atualizações. Encerramentos
podem distinguir borda, interior e causa desconhecida; a espera desconta a ausência
já consumida no detector e na entrega. Os campos do operador herdam o perfil quando
não há valor explícito. Atualização de quadro não renova a recência da ocorrência.

Novos perfis preferem a ocorrência confirmada mais recente em caso de empate.
A escolha explícita de manter o interesse atual continua válida. Durante a troca,
o comando anterior é invalidado e cancelado; o pipeline continua admitindo eventos
enquanto Stop conclui. Somente o vencedor ainda elegível parte após posse e parada
confirmadas. Resultado antigo não restaura chegada. Se a limpeza exceder o prazo
do movimento, o estado registra falha e recuperação, mantendo a tarefa até sua
conclusão, sem autorizar nova movimentação.

Testes sintéticos exercitam catálogo, interface, retenção e concorrência, inclusive
A → B → C, perda de controle, Stop incerto, resultado tardio e retorno sem interesse.
A interface usa o idioma selecionado, inclusive nos atalhos e nas recusas da API.
Cenários de navegador verificam ingress, teclado, toque e sobreposição com os
estilos reais do produto em telas ampla e pequena.
Esses testes não certificam latência, enquadramento ou permanência físicos.
O usuário aprovou a precisão e a velocidade da panorâmica ao vivo da Frente em
uso manual. Essa aprovação não substitui a comparação controlada nem comprova
o ciclo automático de eventos, que continua pendente. O aceite integrado da
Garagem também permanece distinto da preparação qualificada de seus pontos.

A descoberta ONVIF distingue capacidades anunciadas, desconhecidas e contraditórias
de uma validação física. O inventário agrupa presets pelo nó PTZ, preserva espaços
de coordenadas e informa capacidade ocupada sem transformar uma leitura incompleta
em vaga disponível. Consultar o catálogo não certifica criação ou chegada.

A aproximação nativa compartilhada mede separadamente o erro após preset ou
movimento absoluto e o erro final. Com parada, óptica e localização qualificadas,
um offset pode ser refinado pelo navegador existente, dentro do mesmo orçamento
e tolerância. Falta de confiança, substituição do alvo e parada incerta continuam
interrompendo a operação. Uma correção não cria um offset global de calibração.

O catálogo, os rascunhos, a aplicação da configuração e a fila de preparação
persistem suas revisões e resultados. A criação registra a intenção antes de
acionar a câmera; a reconciliação distingue um preset ausente de outro que
reutilizou seu número. Existência e propriedade não certificam localização ou
retorno. Uma falha de retorno preserva também a causa anterior da preparação.

Esses contratos passaram por regressão de software. A preparação de um ponto
criado pela aplicação foi concluída em cada câmera, Frente e Garagem, com
chegada e retorno original confirmados por imagem. A recuperação inicial da
Garagem exigiu assistência explícita; ensaios posteriores comprovaram retorno
autônomo. Três repetições de um ponto por câmera confirmaram chegada e retorno
dentro de 12 pixels na análise de 960 pixels de largura. Dois novos pontos distantes
da Frente também foram criados e validados; outro destino falhou na resposta vertical
e permaneceu sem preset. A captura usa o MediaMTX. A comparação de seis destinos
com três repetições continua pendente; esses resultados não certificam cobertura
nem ganho de velocidade.

Na Garagem, dois pontos absolutos locais foram preparados e verificados sem
ocupar presets físicos. Um chegou com erro de 0,62 pixel e dispensou correção;
o outro reduziu o erro de 26,90 para 10,45 pixels com um refinamento visual.
Os retornos originais foram confirmados. Isso comprova absoluto preparado com
e sem refinamento, mas não conversão arbitrária de qualquer pixel em coordenada
ONVIF. Os números usam a análise de 960 pixels e a tolerância de 12 pixels.

A interrupção e a retomada do preparo também foram demonstradas na Garagem:
a recuperação restaurou a origem, a retomada concluiu somente o ponto pendente
e preservou o resultado já verificado. Os oito presets do inventário permaneceram
inalterados. A jornada integral após uma nova panorâmica, a comparação completa
e a leitura por tecnologia assistiva continuam pendentes.

O catálogo agora conserva vínculos separados para cada panorâmica da mesma fonte,
inclusive a referência óptica de cada observação. Reconhecer uma candidata não
remove os pontos qualificados da panorâmica ativa; uma mudança no recurso físico
invalida todos os vínculos afetados. Centro fora da área fotografada pode ficar
sem localização, preservando o preset. Esses dois ajustes passaram nos testes
de software. A coexistência foi comprovada fisicamente na Garagem: um preset
foi qualificado na nova panorâmica, com erro final de 8,15 pixels após um
refinamento, preservando as oito referências da panorâmica ativa e os oito
presets físicos. O retorno original teve erro de 0,18 pixel. A nova panorâmica
não foi ativada automaticamente. O ramo específico de centro fora da cobertura
ainda não foi exercitado fisicamente.

Um preset da Garagem permaneceu sem localização em um ensaio real; o fluxo
restaurou o enquadramento inicial com erro de 1,70 pixel, confirmou a parada e
preservou os oito presets e os oito pontos preparados. Isso valida o resultado
parcial com recuperação, mas não comprova que a causa foi falta de cobertura.
A mensagem de localização descreve somente essa falha; o retorno e a parada
são informados separadamente pelo acompanhamento da operação.
Quando o resultado pertence a outra panorâmica ou revisão, a interface avisa
e não oferece retomar seus pontos a partir da imagem exibida. Parar a operação
ou recuperar o enquadramento continua disponível. Esse contrato passou em
testes de software e foi conferido na interface da Garagem após a atualização:
a imagem ativa mantém seus oito marcadores e o novo ponto aparece na candidata;
a retomada dos pontos fica disponível somente no contexto correspondente.

Um salto nativo sem transição visual reconhecida pode exigir nova observação
após Stop confirmado. O navegador não reenvia o comando: renova a imagem e mantém
as verificações de localização, óptica e chegada. O diagnóstico distingue esse
endpoint observado da transição efetivamente vista. Transporte incerto, parada
inconclusiva ou imagem sem confiança não autorizam continuar.
Esse caminho foi exercitado na validação física do segundo ponto distante:
chegada de 11,49 pixels após nova observação, sem reenviar o comando nativo,
e retorno original de 6,47 pixels. Isso não mede ganho de velocidade.

Uma comparação física foi interrompida por falsa divergência na navegação visual:
o ponto intermediário mudou, mas seu erro foi comparado ao do ponto anterior.
O navegador agora compara partida e chegada do mesmo alvo quando ele muda;
divergência real continua recusada. Regressão de software aprovada, revalidação
física e comparação completa ainda pendentes.

A configuração mostra os pontos localizados na imagem principal e mantém os
demais na lista, sem inventar posições. Selecionar um marcador não movimenta a
câmera. Consulta do inventário, mapeamento físico e atualização da panorâmica
ficam agrupados, com indicação explícita das ações que movimentam a câmera.
Conflitos entre a edição local e uma posição verificada são apresentados com
orientação para recarregar os pontos, preservando o rascunho para revisão.
Uma recuperação pode retornar ao enquadramento inicial sem retomar os pontos
pendentes; essa retomada permanece uma ação separada.

Preparação e consumidores compartilham o catálogo de referências verificadas,
vinculadas à fonte e à geometria atuais. A posição observada após a chamada
nativa permanece distinta da posição final refinada. O contrato permite chamar
um preset sem refinamento mecânico, observando onde ele chegou; essa observação
não equivale à confirmação do destino solicitado. O aceite manual da Frente
não certifica eventos de posição fixa nem os demais cenários de integração.

Referências sem telemetria óptica podem exigir compatibilidade visual com o
modelo panorâmico vinculado. Essa política não declara zoom fixo: a imagem
recente, a lente, o suporte geométrico e a validação reservada continuam
obrigatórios depois da chegada. Telemetria esperada que falhou não é convertida
silenciosamente em prova visual. Presets importados permanecem externos e não
ganham propriedade de limpeza pela associação.

Uma referência intermediária pode encurtar o percurso sem exigir centragem
exata no próprio marco. Sua chegada observada não certifica o alvo final; a
precisão continua sendo verificada no destino solicitado. A captura respeita
a transmissão configurada, inclusive centralizadores, e não abre um stream
direto na câmera como alternativa silenciosa após falha de vídeo.

A entrega atual prioriza o preparo completo na configuração da câmera.
Consumo em eventos de posição fixa é a integração posterior prioritária;
rastreamento contínuo de alvos móveis permanece uma etapa futura.

## Histórico de seguimento móvel — 20/10/2026

## Candidato de latência e arbitragem, 26/10

O apontamento estático arbitra novas ocorrências durante a aquisição e o retorno ordinário. Reutiliza o cancelamento, Stop e concessão existentes; limite de frequência impede cancelar uma viagem quando o novo alvo não pode ser admitido. Retorno manual, recuperação e encerramento por prazo/orçamento permanecem protegidos. O produto encerra novas saídas ao atingir a reserva de retorno, sem cancelar o próprio retorno em andamento.

O navegador compartilhado considera marcos nativos intermediários já verificados somente quando encurtam materialmente o trajeto. Confirma a imagem no marco antes da correção final. A preparação explícita da vista atual exige uma saída curta e um retorno nativo observado, com no máximo dois movimentos, vínculo de fonte/geometria e Stop confirmado. Não é executada implicitamente pela aquisição. Falha de retorno preserva o recurso e a pendência para reconciliação.

Uma sonda curta eficaz pode orientar a duração inicial de outra sonda, na mesma referência, região e direção, por até um dia. Não reutiliza ganho, não amplia o limite de pulso e mede novamente a resposta física. Referências inválidas ou indisponíveis conservam o caminho visual anterior. Testes de software exercitam as transições e recusas; redução real de latência, enquadramento de pessoas e seguimento móvel exigem observações físicas distintas.

## Compensação relativa com a imagem exata do detector

A semente visual conserva pontos distribuídos de fundo, fora da caixa do alvo e da margem de suporte do fluxo. Cada medição compara a mesma imagem original com o quadro atual; não encadeia orientações nem renova identidade. Correspondências que entram no envelope atual do alvo e sobreposições fixas são excluídas antes do ajuste compartilhado de rotação, com partição reservada e suporte geométrico inalterados.

A alternativa relativa exige as duas poses globais qualificadas, mesma lente, capturas e referência. Só é usada se reduzir o escore de erro e concordar com a projeção global dentro do orçamento combinado. A orientação global publicada permanece intacta; método, rotação relativa, escore próprio e soma global ficam separados no diagnóstico. O consumidor verifica a conversão de escala do erro relativo antes de aplicá-lo à previsão existente. Os escores são critérios de engenharia, não limites probabilísticos garantidos.

O ajuste compartilhado modela os dois primeiros coeficientes radiais. Lentes com outros coeficientes não nulos mantêm a compensação global; não são aproximadas silenciosamente. Falta de fundo distribuído, recorte material pequeno ou desacordo também conserva o caminho global qualificado. Perda do fluxo do alvo não pode ser substituída por movimento do fundo.

O recorte em modo de movimento já preserva a imagem inteira e informa a região de inferência. A semente existente aproveita esses pixels; nenhum decoder, captura paralela ou cache global foi acrescentado. O replay limitado conserva também os pontos de fundo para reprodução. Testes com fundo/alvo independentes exercitam previsão e feedback, mas o candidato ainda precisa de ensaio físico com pessoa, enquadramento e recuperação. Recortes de diagnóstico em quadros antigos não equivalem a detecções reais.

## Previsão curta refinada pelo fluxo compensado

O navegador compartilhado pode refinar uma previsão já admitida do detector com a taxa visual compensada pelo movimento da câmera. A medição precisa partir da última captura e direção confirmadas, manter fonte, lente e referência, superar o ruído de pose e concordar com a trajetória recente. A divergência do refinamento somada ao escore de qualidade deve caber em metade da tolerância vigente. Esse escore é um critério de engenharia, não uma garantia probabilística de erro físico.

A previsão original passa primeiro pelas verificações existentes de cobertura, projeção e divergência histórica. O refinamento passa pelas mesmas verificações; sua recusa conserva a previsão original válida. Como a pose é publicada antes do fluxo opcional, o consumidor pode projetar a última medição concluída em uma pose posterior da mesma fonte. Isso não renova a idade da medição nem repete o processamento da pose. Uma recusa mais recente não é ocultada por uma medição antiga favorável.

O refinamento altera somente a direção prevista usada pelo feedback existente. Mantém história, identidade, sequência, horizonte e idade da detecção; não inicia seguimento sozinho, não prolonga validade e não escreve posições previstas no rastro observado. `control_eligible=false` na compensação isolada continua significando ausência de autoridade própria: somente a combinação com uma previsão válida pode afetar o controle. Stop, retorno, posse e orçamento permanecem no mesmo caminho.

Contrastes de software exercitam o consumidor real de previsão e feedback, inclusive câmera móvel com fundo imóvel, estimativa invertida ou ruidosa, publicação posterior, expiração, mudança de alvo e preservação de recusas. As poses dos cenários são conhecidas; não certificam associação de pessoas, oclusão real, enquadramento Wide/Zoom ou latência física. O candidato ainda não foi carregado no backend da câmera. A soma dos erros das duas localizações globais pode recusar todos os pares de uma sequência real, mesmo com fluxo útil. A disponibilidade do refinamento precisa ser medida; erro relativo qualificado entre quadros é uma alternativa a avaliar no caminho visual existente, sem reduzir arbitrariamente a tolerância.

## Compensação diagnóstica do fluxo por pose

A imagem selecionada pode conservar sua pose original, ligada à captura e à referência realmente carregada. O observador projeta cada correspondência com a lente e a pose da respectiva imagem, estimando deslocamento residual e variação de direção mundial. Captura, referência, lente ou qualidade incompatíveis recusam a compensação e preservam o diagnóstico de fluxo bruto. As duas poses e os pixels exatos permanecem recuperáveis pelo replay privado existente.

A estimativa isolada não autoriza movimento, renova identidade ou entra no rastro observado. Seu uso como refinamento exige a previsão qualificada descrita acima. O tempo usa publicação, não exposição certificada. A dispersão e a soma dos erros de validação das poses são diagnósticos, não um limite físico garantido. Testes com rotações conhecidas não certificam localização real, paralaxe, oclusão, Zoom ou seguimento de pessoas.

O fluxo temporal limita níveis de pirâmide que deixariam menos de duas janelas no eixo curto da imagem. O modo explícito de deslocamento grande conserva a busca anterior. Limiares de correspondência e retenção permanecem; falta de suporte continua recusada.

## Replay privado do par usado pelo fluxo do alvo

O observador pode conservar o primeiro par de rasters realmente comparados pelo fluxo: imagem selecionada e quadro seguinte, com pontos, captura, geometria da região e hash dos pixels. A retenção não reconstrói a imagem do detector a partir de um quadro posterior. Usa o gravador de replay existente após Stop e drenagem, com uma vaga `target-flow` e o mesmo limite global de armazenamento. O par exige espaço integral; recusa por memória, disco ou vaga ocupada preserva evidências anteriores.

O escopo `target_flow_input_pair` e `complete=true` significam apenas dois insumos recuperáveis. Não provam identidade, visibilidade, trajetória completa, associação correta ou êxito físico. O replay não muda direção, predição, rastro ou orçamento do motor. A largura registrada é a da região efetivamente medida, e `image_geometry` mantém sua transformação para a fonte. Fonte única permanece o caminho básico.

## Imagem selecionada para diagnóstico entre detecções

O operador de atenção pode reter uma única imagem cinza da ocorrência selecionada por dispositivo, limitada a 960 pixels por eixo e validade de 1 segundo. Captura, sequência, publicação, fonte e geometria do recorte vinculam os pixels à observação; candidatos enfileirados não retêm imagens. Troca, encerramento, pausa e expiração liberam a referência. O recorte é comparado no mesmo retângulo de suporte real, sem tratar preenchimento preto como cena.

O navegador encaminha essa referência ao observador visual existente. A imagem de origem é fixada na entrada do quadro, antes da localização; o observador conserva apenas um quadro em trabalho e um pendente. A pose é publicada antes da medição de fluxo bidirecional. Resultados `target_flow` são medidas privadas limitadas ao diário existente; não renovam a observação do detector, não entram no rastro e não certificam identidade, visibilidade ou chegada. Somente o refinamento admitido pelas verificações da previsão pode afetar o feedback. Falha opcional não invalida a pose nem substitui Stop/retorno. O quadro seguinte precisa ser nativo da mesma fonte; transformação desconhecida é recusada. A ponte ainda precisa de contraste em pessoas reais e validação de deriva em ensaio físico delimitado. Não constitui aceite físico de tracking nem de Zoom.

## Evidência do primeiro seguimento — 26/10/2026

O replay da primeira janela de seguimento possui uma vaga própria, preservada
mesmo quando a preparação já preencheu as cotas de aceitos e rejeitados. A vaga
registra tanto sucesso quanto falha, mantém pixels e proveniência e não substitui
replays anteriores. O limite global de armazenamento, a reserva de imagens
obrigatórias e a escrita somente após Stop continuam vigentes. Ausência de espaço
recusa a evidência opcional sem interromper parada ou recuperação.

Esse registro melhora o diagnóstico; não qualifica o seguimento nem altera
comandos, velocidades, critérios geométricos ou capacidades exigidas.

## Orçamento de comandos da campanha — 26/10/2026

Campanhas panorâmicas podem definir `campaign_command_budget` no perfil de atenção,
com `maximum_commands` e `return_commands_reserved`, além de `campaign_ends_at`.
O orçamento é opcional; os perfis existentes mantêm o comportamento anterior.
A contagem é persistida por perfil e prazo, antes do transporte, no armazenamento
já usado pela atenção. Pulsos, aproximações por referência nativa e renovações de
velocidade usam a mesma reserva do navegador. Tentativas incertas não são devolvidas.
A preparação de resposta consome a cota comum; somente o retorno pode usar a reserva.
Stop e liberação continuam possíveis após esgotar o orçamento.

Trocar de navegação, pausar, reiniciar ou remover o campo do perfil mantendo o mesmo
prazo não repõe comandos consumidos. Alterar os limites depois da primeira reserva
é recusado. Outro prazo identifica outra campanha e exige protocolo/autorização
correspondentes; não deve ser usado para repetir um ensaio esgotado.
O status da atenção expõe consumo e limites; os recibos acompanham o histórico do
navegador. Esses números são reservas conservadoras de tentativas, não prova de
movimento físico. O limite de requisições por minuto continua sendo outra medida.

Validação cobre persistência, concorrência de conexões, reserva de retorno,
preparação, pulsos, referência nativa, renovação e passagem pelo controlador.
Ainda não carregado ou ensaiado fisicamente; caminhada e Zoom seguem sem aceite.

## Feedback durante captura e diagnóstico — 26/10/2026

O scanner consulta o mesmo feedback visual durante as esperas pela próxima imagem,
pela análise de estabilidade e pela preparação do diagnóstico. Atualização de
velocidade, parada, expiração do alvo e cancelamento mantêm o caminho compartilhado.
Falhas iniciam Stop e drenam a tarefa pendente antes de permitir outra operação.
Não há controlador adicional, aumento de duração ou relaxamento de frescor.
Uma previsão de velocidade recusada não é tratada como alvo parado: não gera
correção calculada com velocidade presumida zero. A continuação limitada na
velocidade original ainda pode renovar o comando quando a direção visual recente
e a correção restante a justificam, com as mesmas guardas, prazo e orçamento.
Essa continuação não certifica velocidade de cruzeiro nem predição do alvo.
Uma previsão dentro da tolerância de centro exige nova observação parada, limitada
a duas renovações de imagem. Somente a posição observada pode certificar chegada;
a previsão não é erro de resolução.
A reprodução local cobre as três esperas, atrasos de alvo e localização, aquisição
nas duas direções e recusa de chegada apenas prevista. Não certifica latência
física ou seguimento de alvos móveis.

## Sondagem durante retorno com capacidade atual — 25/10/2026

Uma sondagem longa solicitada na qualificação pode ocorrer uma única vez durante
o retorno, enquanto a câmera está parada e a capacidade visual vigente e os dois
sentidos autorizam sua duração. O mesmo navegador revalida antes de atuar, consome
o orçamento compartilhado e exige reenquadramento do destino depois da sondagem.
Não se aplica a alvos dinâmicos; chamadas sem sondagem e sondagens curtas mantêm
o caminho existente. Capacidade histórica ou vencida não autoriza movimento.

Na preparação posterior, limpar a calibração exige começar pelo pulso básico
limitado, mesmo que a qualificação anterior tenha medido um pulso longo. Somente
a capacidade recém-medida pode autorizar a extensão já existente. Retorno, Stop
e tratamento de falhas permanecem obrigatórios. Software não certifica taxa
física, seguimento de caminhada, Zoom ou outras câmeras.

## Contrato de sondagem com capacidade existente — 25/10/2026

A qualificação aceita solicitar até 1,2 segundo na velocidade padrão 0,1,
como já suporta o navegador compartilhado. O navegador continua recusando
pulso maior que a capacidade atual, resposta unidirecional, geometria alterada,
capacidade vencida e câmera sem parada confirmada. Velocidades finas mantêm
limite de 0,6 segundo; maiores que 0,1 mantêm 0,24 segundo. Duração padrão
permanece 0,12 segundo. Aceitar a requisição não certifica movimento ou tracking.


## Observação recente durante análise de estabilidade — 25/10/2026

O navegador fornece imagens da captura já aberta ao observador de movimento
mesmo enquanto a análise de estabilidade trabalha. A leitura compartilha validação
atômica, preserva o cursor principal e mantém cadência e fila limitadas. Geometria
inválida interrompe pelo Stop existente. Não há segundo controlador ou decoder.
Regressões cobrem segunda imagem, atualização, parada, cancelamento e expiração.
Essa correção de software não certifica seguimento físico, Zoom ou latência do motor.


## Captura sem observações artificiais — 25/10/2026

O capturador FFmpeg seleciona quadros de entrada sem duplicá-los para preencher a
cadência solicitada. Lacunas, taxa baixa e timestamps regressivos/ausentes não
viram cópias de uma observação antiga. O relógio interno do encoder JPEG é
normalizado depois da seleção e descartado na saída; não certifica exposição.
Recepção, publicação, identidade e geometria continuam no contrato existente.

87 testes de captura/serviço/inicialização/hub passaram, incluindo sete cenários
semânticos com FFmpeg real. Comparação sequencial A/B/A na Frente observou 38/0/50
duplicatas consecutivas exatas; candidato final recebeu 228 quadros sem duplicatas,
reinícios ou falhas de decodificação. Avisos de codec continuam registrados.
Captura somente leitura, sem movimento ou recarga do backend principal. A mudança
não certifica latência de atuação, enquadramento, Zoom, rastro ou seguimento móvel.

## Proveniência dos dois intervalos de taxa — 25/10/2026

A taxa visual conserva os dois extremos de seu intervalo de comparação, inclusive
quando um quadro de baixo deslocamento deixa um intervalo entre as duas medições.
O conjunto anterior de três identificadores omitia um extremo nesse caso.
A correção preserva cálculo, temporização e comandos; adiciona a proveniência ao
modelo e ao diagnóstico da proposta de velocidade.

Dois testes reproduziram a ausência; os 979 testes de observações, navegação e
atenção passaram. Auditoria independente de matrizes/relógios em 103 quadros
preservados confirmou as taxas e a equivalência numérica antes/depois da correção.
Nos dois pulsos de 0,6 segundo analisados, a taxa chegou depois do Stop; no episódio
móvel mais longo houve pouca margem. Isso não certifica cruzeiro mecânico, seguimento
ou enquadramento. A correção ainda não foi carregada no backend físico.

## Geometria temporal preservada por comando — 25/10/2026

O navegador conserva uma cópia das até 32 observações concluídas de cada comando,
após encerrar o observador, junto do resumo existente. Isso mantém identidade,
poses, recusas e relógios para diagnóstico depois que o histórico compartilhado gira.
Não adiciona imagens ou localização, não concede capacidade nem certifica chegada.
O limite é por comando; não representa todos os quadros do vídeo.

As regressões cobrem rotação do histórico, geometria independente, falha e
cancelamento. Os 977 testes de observações, navegação e atenção passaram.
Reproduções dos dois ensaios recentes preservam a recusa por capacidade abaixo
de um segundo. Recibo de Stop não substitui tempo mecânico; não foi alterado o
modelo de controle. A retenção nova ainda não foi carregada no backend físico.

## Sondagem finita das velocidades finas — 25/10/2026

O ensaio de qualificação aceita os níveis existentes 0,025 e 0,05, limitados a
0,6 segundo, conservando evidência visual e recuperação. Esses resultados não
substituem o ganho medido em 0,1, não herdam sua capacidade nem liberam seguimento.
Velocidades acima de 0,1 permanecem limitadas a 0,24 segundo. Foram aprovados
1.030 testes dos consumidores; resposta física nas novas sondagens ainda pendente.

## Taxa inicial sem diluição pela partida — 25/10/2026

O medidor prefere o par recente quando há deslocamento observável e intervalo válido;
acumula quadros apenas quando necessário para superar o ruído. Isso evita misturar
quadros parados na primeira taxa após a partida. Quadros mais frequentes que 80
milissegundos também conservam a âncora até o intervalo ser válido, mantendo duas taxas concordantes,
limites temporais, frescor e Stop. As duas regressões foram reproduzidas antes da correção.
Os 1.124 testes do navegador, observações e scanner passaram em 254,51 segundos.

A matriz diagnóstica de capacidade e atraso preserva seis reprovações em doze casos.
Melhora do localizador ou da primeira taxa não libera automaticamente a preparação:
ainda falta comprovar margem temporal dentro do deslocamento seguro e seguimento real.

## Primeira taxa visual em movimento lento — 25/10/2026

O medidor acumula pequenos deslocamentos também antes da primeira taxa qualificada.
Mantém uma observação recente separada: se a âncora acumulada exceder o intervalo,
um par recente válido ainda pode ser usado. Ruído mínimo, intervalo máximo,
duas taxas concordantes, reinício por mudança de velocidade, frescor, reserva e
Stop permanecem obrigatórios. Ruído sem deslocamento e intervalos excessivos não qualificam taxa.
Os 1.122 testes do navegador, observações e scanner passaram em 250,93 segundos.

Uma tentativa que guardava apenas a âncora foi rejeitada na simulação lenta; a
correção conserva ambas as observações. Isso evita perder a inicialização, mas não
certifica preparação, seguimento físico ou enquadramento. A limitação de capacidade
observada na preparação real continua pendente, sem redução dos critérios.

## Localização geométrica com hipóteses em lote — 25/10/2026

O ajuste da orientação calcula as mesmas 128 hipóteses determinísticas em quatro
blocos. Reutiliza alinhamento de raios e projeção, mantém a primeira hipótese nos
empates e limita a memória intermediária. Partição de validação independente,
resíduos, suporte espacial e rejeição de ambiguidades permanecem iguais. A
reconstrução continua usando o mesmo alinhamento para entradas individuais.

Comparação offline em 96 conjuntos de correspondências de um replay móvel
preservou todos os resultados, incluindo 36 recusas, sem diferença numérica na
amostra. O cálculo isolado consumiu cerca de 36% do tempo anterior nesse ensaio;
isso não representa a latência total da câmera nem certifica outras cenas.
As suítes pertinentes passaram 1.220 testes. A alteração ainda não foi carregada ou validada fisicamente. A preparação e o
seguimento móvel continuam com pendências; não reduzir limites para compensá-las.


## Orçamento único para atualizações de seguimento — 25/10/2026

As atualizações dentro da janela de seguimento usam a reserva compartilhada do
navegador, incluindo os movimentos iniciais. O teto duplicado de oito atualizações
podia interromper silenciosamente a correção antes do prazo e do orçamento global.
Cada envio continua dependendo de reserva persistida, imagem recente, capacidade,
transporte exclusivo e prazo. Esgotamento recusa a próxima tentativa antes do
transporte e confirma a parada. Movimentos finitos sem janela de seguimento
conservam seu teto anterior.

Regressões reutilizam o cenário de alvo móvel e incluem pulsos curtos e orçamento
esgotado. Uma matriz diagnóstica continua reprovando três casos com atraso; a
exigência de preparação não foi reduzida. Alteração validada em software, ainda
não carregada nem aprovada fisicamente. Seguimento móvel continua sem aceite.


## Consulta de feedback durante a estabilidade — 25/10/2026

O scanner compartilhado consulta o mesmo feedback também durante a espera pelo
trabalhador de estabilidade. Atualização, Stop, expiração do alvo e cancelamento
não precisam aguardar o término dessa análise; a drenagem do trabalhador continua
obrigatória antes de outra operação física. O diagnóstico conserva a distinção
entre comando não confirmado e observação interrompida após aceite.

A regressão reproduz custos medidos da tentativa anterior, sem afirmar o instante
não registrado de conclusão da localização. Novos timestamps separam oferta,
início/fim da localização e fim do planejamento. O limite de 350 milissegundos,
a geometria e a validação de chegada permanecem.

Carregada na Frente, a alteração ainda não recebeu uma prova móvel: a preparação
interrompeu antes de habilitar o pipeline. Duas correções de aproximadamente 150 e
142 milissegundos produziram 11,04 e 22,72 pixels; a resposta finita mais rápida
reduziu a capacidade conservadora a 0,689 segundo, abaixo do requisito de um
segundo. A reprodução da conta no produto confirmou esse resultado. O retorno
foi confirmado em 10,40 pixels/960, sem comando adicional de navegação. Pilotos
encerrados e perfil pausado. Revisar a relação entre pulsos finitos, transporte de
Stop e capacidade antes de repetir; nenhuma prova de seguimento móvel nesta etapa.


## Feedback visual sem espera pela estabilidade — 25/10/2026

O scanner oferece o quadro ao consumidor de localização antes de processar a
estabilidade e o diagnóstico. O consumidor existente continua limitado a um
trabalhador e um quadro pendente; erros, mudança de captura, frescor, Stop e
aceite de chegada conservam suas verificações. Uma regressão reproduz a espera
anterior e exige que a localização possa concluir enquanto a estabilidade
continua trabalhando. Não há novo controlador ou ajuste do limite temporal.

A motivação foi uma reação física a pessoa passando: a continuação planejada
chegou ao guard com imagem de 378 milissegundos, acima do limite de 350, e foi
recusada antes do transporte. A Wide mostrou a pessoa perto do centro horizontal
por um instante, mas a Zoom cortou seu corpo e não houve seguimento sustentado.
A primeira mudança da cena ocorreu entre 3,34 e 4,32 segundos após abertura do
candidato, pela recepção local das imagens. O retorno foi confirmado em 9,27
pixels/960. Esse resultado foi obtido antes da oferta antecipada.

Em nova prova com a oferta antecipada, um veículo provocou movimento, mas a
inversão planejada novamente expirou antes do transporte: 383 milissegundos.
O retorno foi confirmado em 5,89 pixels/960. A mudança remove uma espera, mas
não resolveu o seguimento. A próxima regressão deve cobrir a consulta da pose
pronta enquanto a estabilidade ainda trabalha e o custo de planejamento e
persistência, conservando o guard temporal. Não repetir o ensaio equivalente.

## Resposta inicial limitada e preparação sem recall intermediário — 25/10/2026

O planejamento compartilhado de partida limita a duração à resposta observada
até duas medições qualificadas no mesmo sentido. Navegação e retorno usam a
mesma regra; a contagem é limitada e invalidada junto do modelo, inclusive após
preset, mudança de orientação e nova fronteira estacionária. Cache antigo sem
contagem conserva o comportamento cauteloso. Isso não certifica linearidade ou
velocidade contínua da câmera.

A preparação aproxima por referência nativa antes de medir o motor, quando
aplicável. Depois da sondagem, o retorno usa o navegador visual existente; um
recall intermediário apagava os ganhos que a própria preparação precisava
verificar. A invalidação após preset, a resposta bidirecional e o aceite visual
permanecem obrigatórios.

Regressões cobrem o planejamento da sequência real C20 em pan/tilt com sinais
invertidos e a composição entre preset, medição e retorno. Validação de software
não comprova seguimento físico, enquadramento Zoom ou melhora de latência.

## Preparação física após correções — 25/10/2026

Uma preparação na Frente qualificou pan bidirecional e chegou ao home com
10,48 pixels de erro em 23,50 segundos. O retorno final ficou em 10,47 pixels.
O pipeline permaneceu desativado: não houve atualização de velocidade nem Stop
causado pelo feedback visual. As cinco correções finitas deixaram de 0,016 a
0,298 segundos após o transporte, abaixo dos 0,36 segundos mínimos necessários
para duas medições de taxa e margem de atuação no caminho estático atual.

A primeira transição visual das correções foi detectada após Stop confirmado.
Essa medição não separa atraso de motor e vídeo. Tilt não foi exercitado;
seguimento móvel, Zoom e rastro continuam sem aceite. Replays não foram gravados
por limite de armazenamento; as imagens inspecionadas mostram início e fim.
O próximo ensaio precisa preservar evidência intermediária e exercer feedback
em um percurso compatível com a capacidade já medida, sem relaxar frescor ou
promover ganho de pulso finito a velocidade contínua.

## Retorno com imagem renovada e contagem causal — 25/10/2026

Cada tentativa de navegação grava o ordinal no ponto em que reserva o comando,
inclusive a qualificação de velocidade e tentativas recusadas antes do transporte.
O ordinal não comprova envio ou movimento; os recibos e o estado da tentativa
continuam separados. O orçamento compartilhado não foi ampliado.

Se a imagem da correção de retorno expirar enquanto a câmera permanece parada,
o fluxo pode renová-la até duas vezes pelo verificador de estabilidade existente.
A comparação com a referência e a direção são recalculadas sobre a nova imagem;
o preset não é reenviado e comandos já consumidos não são repostos. Troca de
quadro, relógio inválido, falha geométrica, cancelamento ou parada não confirmada
não recebem essa recuperação automática.

O ensaio inicial chegou aos três destinos, mas falhou na recuperação final por
expiração; a recuperação reservada confirmou 2,77 pixels. Após a correção, uma
nova qualificação integral passou: três chegadas dentro de 12 pixels/960 e
retorno original em 0,71 pixel, com imagens Wide inspecionadas e perfil pronto.
O recall bastou nessa execução; a renovação por expiração não foi exercitada.
As etapas levaram de 12 a 33 segundos. Não houve atualização de velocidade por
feedback nem aceite de seguimento de pessoas ou enquadramento Zoom. Pilotos
encerrados desativados; reutilizar a qualificação vinculada para o próximo ensaio.

## Orçamento de sondagens e correções finas — 25/10/2026

A identificação da resposta mecânica por eixo e sentido consome o orçamento total
compartilhado de navegação. Ela não consome as seis correções finas reservadas ao
controle com resposta conhecida. Antes, seis sondagens próximas ao destino podiam
encerrar o percurso antes da primeira correção com feedback.

O teto total, o limite de seis correções finas e o aceite visual de até 12 pixels
permanecem separados e limitados. Os testes cobrem chegada simulada após identificação,
esgotamento do teto total e encerramento após seis correções sem convergência.
Essa correção de contabilização não comprova precisão ou latência na câmera real.

## Comparação contextual do retorno — 25/10/2026

Quando a comparação fotográfica comum não encontra suporte suficiente, o retorno pode reutilizar o matcher contextual do localizador vinculado à fonte e à lente. A fotografia original permanece a referência; orientação anterior ou posição ONVIF não comprovam chegada. O fallback exige validação independente de rotação e mantém a métrica de deslocamento, distribuição espacial e sobreposição do comparador comum.

As verificações antes de mover, após parar e nas correções usam esse caminho compartilhado. Comparação comum válida não é substituída; ausência dos modelos locais ou falha de geometria mantém o retorno não confirmado. A recuperação não baixa modelos pela rede. A rota de retorno aceita `verify_only=true` para conferir a imagem parada e limpar apenas o retorno confirmado, sem apontamento ou correção adicional; falha preserva a pendência. A integração foi verificada com imagens arquivadas e testes de software; ainda requer aceite físico do retorno e do seguimento.

## Correção visual de destino estático — 25/10/2026

O apontamento estático usa o mesmo observador visual do seguimento durante uma
correção com resposta já conhecida e velocidade contínua padrão. A pose recente
pode reduzir a velocidade ou solicitar Stop antes do prazo original. Isso não
transforma a direção fixa em alvo móvel, não abre uma janela renovável e não
amplia orçamento. Sondagens sem resposta qualificada continuam separadas.

Uma interrupção por feedback não qualifica o ganho do pulso completo nem uma
fronteira estacionária. A chegada exige nova medição após a parada; a pose
transitória não a certifica. O resumo das imagens permanece vinculado à operação
original mesmo quando uma atualização de velocidade consome outro comando.

A integração reutiliza captura, localização, atuação e verificações existentes,
sem exigir segunda lente. A validação sintética não certifica retorno físico,
precisão mecânica ou acompanhamento de pessoas na câmera real.

## Direção após substituição legítima da captura — 24/10/2026

O cache retém pares causais com captura e idade originais; guardar um par não
permite usá-lo automaticamente. No mesmo leitor, a sequência continua sendo
verificada. Em outro leitor ou geração, o navegador exige sua própria localização
bem-sucedida do quadro atual, recente e parado, sem transformação de recorte.
Troca de quadro, resultado, identidade, tempo ou comando invalida essa prova.
Falha em nova localização também a elimina. A seleção mantém concordância de
pelo menos dois comandos e localidade geométrica; usa somente o sentido.

O serviço conserva os vínculos existentes de dispositivo, fonte, óptica e modelo.
Essa revalidação não transfere velocidade/histórico de alvo, não renova observações
e não concede ganhos, duração ou orçamento de movimento. O contrato separado de
reuso de resposta do motor não foi ampliado. Não exige posição PTZ numérica ou Zoom.
Testes incluem retorno por preset e visual; aceite físico continua pendente.

## Demanda de captura compartilhada durante atenção — 24/10/2026

O consumidor de sessão e cada movimento usam a mesma política de frequência da
fonte, limitada entre 12 e 60 quadros por segundo. A atenção resolve a fonte pelo
serviço existente, confere câmera/fonte e usa o mesmo cálculo da navegação.
Isso evita alternar o leitor entre 12 e 25/60 quadros por segundo ao encerrar
cada movimento. São frequências solicitadas, não prova da cadência física.

A preparação continua em tarefa cancelável; falha de resolução não impede Stop.
Ao encerrar a sessão, os consumidores são liberados normalmente. Não se mantém
captura artificial depois da liberação, nem se usa a frequência de um observador
de diagnóstico como requisito do produto. A troca legítima de captura entre
sessões exige a revalidação direcional acima; não constitui continuidade de alvo.

Reprodução integrada com leitores sintéticos demonstrou e corrigiu a troca em
fontes de 25 e 60 quadros por segundo, preservando fontes de 5 e 12. Isso não
certifica reação, enquadramento ou rastro no hardware.

## Direção compartilhada no retorno da qualificação — 24/10/2026

A qualificação transmite ao retorno o seletor direcional do mesmo navegador.
O refinamento pode escolher o sentido da primeira sondagem contínua usando
correspondência distribuída com a fotografia original, localização do mesmo
quadro recente e óptica vinculada. A projeção usa o modelo de lente existente;
não pressupõe sinais de pan/tilt, coordenadas nativas ou uma lente adicional.
Duração, ganho, orçamento e verificação final continuam próprios do retorno.

A indicação não autoriza retorno relativo, não substitui uma resposta já medida
e não reabre registros rejeitados ou orçamento esgotado. Mudança de quadro,
expiração ou falha de localização interrompem o caminho. Evidência insuficiente
não é promovida a indicação direcional.

Entre operações, o cache existente pode fornecer apenas as observações direcionais
ao retorno, sem importar o ganho motor. Exige a mesma câmera, fonte, perfil e
identidade óptica, revisão de composição e geometria. O navegador revalida captura,
geração, sequência e idade original de cada observação; cópia ou consulta não
renova os cinco minutos. Histórico limitado a 64 observações, duplicatas excluídas.
Falha crítica de retorno/localização, falha de Stop ou interrupção da limpeza
invalidam o cache, inclusive antes de criar outro navegador. Nenhuma evidência
é reconstruída após reinício do processo.
O reuso exige continuidade do leitor compartilhado. Se o último consumidor fecha
a captura e outra sessão cria uma nova, a indicação anterior é recusada; isso
não autoriza manter captura ou movimento artificialmente para passar o contrato.

O custo físico da localização e o efeito do reuso continuam sem medição no hardware.
Testes de contrato com sinais invertidos e ópticas diferentes não certificam
recuperação da Frente, seguimento móvel ou outras marcas.

## Direção local a partir de comandos observados — 24/10/2026

O navegador compartilhado pode orientar uma sondagem com duas respostas
independentes registradas na própria navegação. Exige comando e Stop confirmados,
quadros ordenados e recentes, mesma captura e geração, vínculo entre a imagem
localizada e o quadro-base do comando, movimento visual distribuído e rotações
válidas. Duplicatas, interrupções, mudança de velocidade e respostas conflitantes
não qualificam direção. O histórico local expira em cinco minutos e mantém o
limite de proximidade de 15 graus do seletor já existente.

Sondagens e qualificação de velocidade usam a comparação visual de precondição
compartilhada; o registro conserva a identidade exata da imagem comparada.
O reuso escolhe somente o sentido da sondagem, sem importar ganho, velocidade ou
calibração de outro dispositivo. Não constitui uma calibração persistente nem
transfere automaticamente histórico entre sessões. Limites, posse e orçamentos
físicos continuam obrigatórios.

Validação de software não comprova recuperação, latência ou enquadramento no
hardware. A comparação adicional pode afetar o tempo de preparação; seu custo
real e o seguimento móvel continuam pendentes de ensaio físico delimitado.

## Aquisição de alvo móvel perto do centro — 24/10/2026

O navegador compartilhado também admite a janela de seguimento quando o alvo
móvel já está na região de correção fina. Preserva o deslocamento equivalente
planejado ao distribuir a correção pela janela qualificada; não aplica duas vezes
a redução de velocidade. Movimento do alvo precisa de histórico válido, resposta
nos dois sentidos e capacidade atual. Alvos parados e sondagens conservam o
controle finito. Autoridade, geometria, frescor, parada e orçamentos não mudam.

As regressões incluem travessias próximas do centro nos dois sentidos, vídeo e
publicação atrasados, resposta vencida, sentido inverso ausente e previsão incerta.
O resultado é de software; enquadramento e seguimento real de pessoas e veículos,
Zoom e generalização física continuam sem aceite.

## Aquisição móvel e reversão na janela compartilhada — 23/10/2026

Um alvo com movimento comprovado pelo histórico pode entrar na janela contínua
usando a duração já qualificada para o eixo, mesmo quando a correção estática seria
curta demais para receber feedback. Exige velocidade contínua, resposta medida nos
dois sentidos, capacidade atual, geometria e observações válidas. Correções finas,
sondagens, alvos estáticos e capacidades ausentes conservam o caminho anterior.

Após duas poses confirmarem o sentido, o ganho finito já medido pode orientar uma
proposta inicial. A telemetria o identifica como estimativa, com idade original e
sem velocidade de cruzeiro certificada. A medição de velocidade por três poses
continua separada. O ganho anterior pode orientar propostas seguintes após o tempo
de resposta; renovar o mesmo comando não reinicia essa espera. A pose atual usa
movimento observado, sem atribuir a ela a velocidade antiga.

Reversões exigem resposta medida no sentido solicitado; velocidades diferentes nos
dois sentidos não são tratadas como iguais. A autoridade, o eixo, o envelope de
velocidade, a janela de seis segundos, o limite de oito atualizações, os orçamentos
e a parada permanecem compartilhados. Expiração da capacidade entre planejamento
e despacho impede o comando. Não há novo controlador ou calibração obrigatória.

Oito travessias sintéticas completas passaram, com publicação atrasada, atraso de
vídeo e localização, aquisição curta ou longa e ambos os sentidos. Preservados os
cenários anteriores de maior precisão. Isso ainda não comprova enquadramento real,
Zoom, identidade, rastro mundial ou funcionamento em outras câmeras.

## Idade do alvo na aquisição e no controle — 23/10/2026

O navegador compartilhado alinha a observação do alvo com sua idade de publicação,
separadamente da idade da pose da câmera. Usa a velocidade estimada pelo histórico
existente, sem presumir que o atraso observado seja exclusivamente do motor ou do
vídeo. Sem histórico, cobertura ou concordância suficientes, não extrapola.

A primeira aquisição também pode usar o histórico preparado antes do movimento;
não precisa esperar um ciclo mecânico para corrigir uma direção já ultrapassada
pelo alvo. A previsão conserva o horizonte limitado pelo histórico e não certifica
chegada, visibilidade ou capacidade de movimento. O planejamento e a autoridade
existentes continuam responsáveis por qualificar cada comando.

Regressões isoladas e seis cenários sintéticos de feedback aprovados. A travessia
completa pelo centro e o enquadramento sustentado em hardware continuam pendentes;
esta correção não constitui aceite móvel, Wide ou Zoom.

## Histórico do alvo durante a preparação — 23/10/2026

A aquisição de atenção aproveita a espera pela referência estacionária para
observar o alvo já associado. O mesmo preditor recebe esse histórico ao entrar
no navegador, conservando os timestamps e vínculos de captura originais.
Consultas repetidas não criam amostras; mudança de captura invalida o histórico.
Perda do alvo durante a preparação interrompe a navegação antes do primeiro
movimento, mantendo a parada e a limpeza da sessão.

Não há outro coletor, cache entre operações ou alteração de velocidade,
estabilidade, tolerância ou duração. O histórico pode estar disponível no
primeiro feedback; isso não resolve sozinho a chegada estática nem constitui
aceite de aquisição preditiva ou seguimento físico sustentado.

## Capacidade medida e suspensão com recuperação pendente — 23/10/2026

Uma correção curta atualiza a resposta do eixo sem apagar a capacidade de pulso
comprovada por uma sondagem completa. A capacidade conserva sua idade e orientação
originais; expira em cinco minutos ou após mudança de vista de quinze graus.
Resposta incompatível ou suporte visual insuficiente a invalidam. Resposta mais
rápida reduz a duração para respeitar o deslocamento original; resposta mais lenta
não aumenta esse limite. O traço registra origem e orçamento retido.

Pausar durante uma falha suspende o perfil, para e libera o controle, mas conserva
a falha e a obrigação de retorno. Retomada continua bloqueada até recuperação
comprovada. Essa separação evita reinício automático após um retorno manual.
Regressões de software aprovadas; seguimento físico sustentado ainda não aceito.

## Renovação local pelo ciclo de atenção — 23/10/2026

O acompanhamento panorâmico pode renovar uma sondagem normal previamente
qualificada no mesmo ponto de monitoramento, sem repetir a ida a outro alvo.
A consulta de disponibilidade é passiva. Quando a resposta vinculada expira,
o controlador entra no retorno existente, adquire a concessão e executa
sondagem e volta pelo navegador compartilhado. Durante essa operação, alvos
não iniciam aquisição. A conclusão exige resposta medida, imagem de retorno
recente, limite de enquadramento e controle parado sob a mesma posse.

Somente o eixo, sentido, velocidade e duração já qualificados são reutilizados;
mudar o ponto de monitoramento ou a referência invalida essa preparação.
O limite de cinco minutos e a invalidação espacial permanecem. Respostas de
outros eixos não recebem validade nova por essa sondagem. Câmeras sem essa
qualificação mantêm o caminho anterior; não se pressupõem dois eixos ou Zoom.
Pausa, prazo, limite de movimentos, falha e recuperação usam o ciclo existente.
As decisões distinguem preparação solicitada e comprovada. Integração ainda
pendente de ensaio físico; testes de software não constituem aceite móvel.

## Capacidade reservada para confirmação e recuperação — 23/10/2026

Os replays opcionais da navegação compartilham a cota existente com as imagens
operacionais, reservando capacidade para as três etapas da qualificação, sua
imagem final e uma recuperação. O orçamento considera os bytes descomprimidos
gravados no arquivo, os metadados e os cabeçalhos; o tamanho PNG em memória
não é usado como estimativa do tamanho final. A gravação compartilha a mesma
exclusão com as imagens obrigatórias.

Quando o espaço disponível termina, o replay conserva somente os quadros que
couberam e declara que está incompleto; sem capacidade, registra indisponibilidade.
Falhas de gravação do diagnóstico não substituem o resultado do movimento nem
interrompem a recuperação. Replays anteriores são preservados. A cota total
não aumentou; esta correção de armazenamento não constitui aceite físico móvel.

## Preparação da resposta no ponto de monitoramento — 23/10/2026

A qualificação de atenção aceita uma sondagem opcional na velocidade normal
de 0,1, limitada a 0,6 segundo, depois da etapa de retorno. Ela reutiliza a
medição visual e o cálculo de limite do navegador; somente deslocamento
qualificado atualiza a resposta. O limite maior depende também de suporte
geométrico distribuído e sobreposição suficiente. A restauração final permanece
obrigatória. Sondagens mais rápidas conservam o limite de 0,24 segundo e não
substituem o modelo da velocidade normal.

Essa preparação evita depender de uma resposta medida em outra orientação;
a invalidação por mudança de vista permanece. Ela não certifica seguimento:
a entrada renovável, o enquadramento durante movimento e a lente Zoom ainda
precisam de validação física conjunta. O produto continua usando o mesmo
navegador, cache, autoridade e caminho de parada e recuperação.

## Validade do alvo durante sondagem e estabilização — 23/10/2026

Uma atualização rejeitada invalida o destino vivo até chegar nova observação
qualificada; não restaura a direção inicial mais antiga. A posição anterior
continua disponível para a política de espera após perda, sem autorizar movimento.
A navegação verifica o alvo durante toda a observação, incluindo sondagens de
resposta ainda desconhecida e estabilização após Stop, pelos mesmos caminhos de
velocidade, movimento relativo e absoluto. Expiração interrompe a tentativa,
mas preserva o Stop em andamento e registra seu resultado efetivo.

O ensaio real do candidato anterior confirmou movimento, mas reprovou seguimento
e Zoom. Correções de validade não certificam cadência ou enquadramento; estes
continuam pendentes de nova campanha física com hipótese e orçamento próprios.

## Progresso de enquadramento na atenção — 23/10/2026

A navegação publica progresso visual vinculado ao comando, à concessão, à fonte
e à revisão da panorâmica. A atenção conserva somente a observação mais recente,
rejeita regressões de sequência e exige captura válida com no máximo um segundo.
O estado `FOLLOWING` informa que a direção do alvo foi projetada perto do centro
enquanto o comando ainda está em execução. A interface distingue essa estimativa
da visibilidade do objeto e da chegada parada; ambas permanecem não confirmadas
nesse progresso. O diagnóstico mede o tempo até o processamento do progresso,
incluindo a espera do controlador; não o apresenta como latência física de exposição.

Perda de observação, encerramento e prioridade maior continuam interrompendo a
navegação. O prazo de aquisição não é prolongado, e o retorno mantém seus gates.
`FOCUSED` ainda exige a resposta terminal e a confirmação de Stop existentes.
O novo estado não certifica seguimento físico, lente Zoom nem visibilidade por
mera projeção. Esses resultados precisam de imagens e telemetria em nova campanha.

## Atualizações de velocidade dentro da correção — 23/10/2026

Na atenção com alvo dinâmico, o mesmo scanner pode atualizar a velocidade sem
aguardar uma parada entre esses comandos. A estimativa usa dois intervalos
concordantes de orientação visual, com três imagens e vínculo de captura.
O tempo é o recebimento local dos quadros; não certifica o instante físico de
exposição nem a resposta da câmera fora do intervalo observado.

Cada atualização usa guarda própria de alvo e imagem, consome orçamento e
permanece no eixo, sentido, velocidade máxima e prazo da correção original.
Velocidades fora do espaço ONVIF normalizado descoberto não são presumidas.
O watchdog e a parada continuam no controlador existente. Comandos alterados
não produzem calibração de pulso completo. Reversões exigem parada e novo cálculo.

O mecanismo ainda termina cada correção com a prova de parada existente. Não
constitui aceite de seguimento contínuo de uma ocorrência: é preciso distinguir
o enquadramento durante movimento da chegada terminal, integrar essa evolução
no ciclo de atenção e comprovar cadência, Wide, Zoom, rastro e recuperação em
nova janela física. Os ensaios móveis anteriormente reprovados permanecem válidos.

## Parada antecipada por observação visual — 23/10/2026

Nas correções de atenção com alvo dinâmico e resposta já conhecida, a navegação
pode interromper o pulso quando uma orientação visual recente indica centro
alcançado, direção ultrapassada ou perda da validade da observação. O alvo
continua sendo validado enquanto o primeiro resultado visual é processado.
A interrupção reutiliza o Stop, a confirmação de estabilidade e a recuperação
do scanner; não aumenta o prazo nem o orçamento do comando.

Um pulso interrompido não qualifica ganho nem limite mecânico. A navegação
relocaliza e mede o alvo atualizado antes de decidir a próxima correção ou
confirmar chegada. Provas de chegada e retorno continuam exigindo parada.
Essa intervenção antecipada ainda não implementa atualização contínua de
velocidade; ganho de cadência, enquadramento móvel e Zoom exigem ensaio físico.

## Observação visual durante aproximação móvel — 23/10/2026

A navegação de atenção passa a preparar orientações visuais durante seus pulsos,
reutilizando os quadros do scanner e o localizador da panorâmica. O processamento
mantém um trabalhador e um quadro pendente substituível; o histórico limita-se
às 32 observações mais recentes. Capturas vencidas, divergentes ou de outro
decodificador não produzem geometria utilizável. O encerramento aguarda o
trabalhador após a limpeza física, inclusive sob cancelamento.

`navigation_motion_observations` distingue esse progresso visual da chegada:
`arrival_verified=false` permanece explícito. O observador não envia comandos,
não substitui Stop nem altera a confirmação final. Atualização contínua de
velocidade e ganho físico de cadência ainda dependem da integração do controle
e de ensaio real; essa preparação de observações não certifica seguimento.


## Continuidade da reprodução MSE — 22/10/2026

O serviço MSE preserva a porta alternativa já vinculada enquanto a porta
solicitada não mudar. Consultas simultâneas de reprodução não devem reiniciar
o serviço por confundir sua própria porta com um conflito. Alterações reais
de fontes ou de porta continuam sendo aplicadas. A regressão cobre dois
clientes concorrentes, mudança de fontes, mudança de porta e nova partida.
Essa correção de disponibilidade não altera cobertura, calibração ou controle físico.

## Preparação de atenção — reaproveitamento de descoberta, 20/10/2026

A atenção panorâmica pode reutilizar metadados ONVIF recentes de uma operação
anterior já parada e fechada, por até 30 segundos contados da descoberta original.
O vínculo exige mesma concessão, fence, fonte, mapeamento e geometria. Configuração,
pose, automação nativa, posse e imagem parada continuam sendo verificadas por operação.
Nenhum consumidor de captura, quadro ou recibo de parada é transferido. Falhas
descartam o reaproveitamento; a telemetria o identifica por `discovery_reused`.
Essa redução de descoberta repetida tem cobertura de software, mas ainda não
comprova ganho físico de latência, seguimento móvel, cobertura ou precisão.

## Atenção física e ensaio local supervisionado — 20/10/2026

Foi acrescentado um percurso explícito de qualificação da atenção, com ida e
retorno observados sob a mesma posse de controle. O registro exige movimento
real, vínculo exato com a referência, chegada até 12 pixels, retorno até 3 pixels
e parada confirmada; leituras e testes sintéticos não produzem qualificação.

O piloto da Frente completou um percurso real: chegada com erro de 11,37 pixels
em 29,99 segundos e retorno com 0,44 pixel em 15,86 segundos, na análise de largura
960. Houve tentativas anteriores reprovadas, preservadas fora do repositório.
Uma rodada aprovada não comprova repetibilidade, enquadramento da lente Zoom nem
acompanhamento de pessoas e veículos em movimento. A latência observada ainda
é inadequada para passagem rápida.

O modo panorâmico físico agora recebe atualizações qualificadas do alvo durante
a aproximação. Observações vencidas interrompem correções; observações novas
podem reiniciar a confirmação após perda temporária, sem reabrir CLOSE explícito.
A ausência de resposta só permite ampliar sondagens após observação causal
de imobilidade. Respostas com atraso inicial são tratadas separadamente por
sentido, sem converter duração em ângulo nem reduzir tolerâncias.

Os ensaios de integração também identificaram atualização ausente do estado
ONVIF após a parada visual e evidência de chegada anterior à limpeza. A execução
passa a confirmar ambos e medir o alvo na imagem final parada. Seguimento móvel,
latência ponta a ponta e conservação do rastro mundial permanecem em validação
física; este checkpoint não declara sua aprovação.

A atenção passa a compartilhar com a panorâmica ao vivo a verificação de chegada
recente sob o mesmo Stop. Quando o quadro parado ainda é o da chegada, sua idade
é de até um segundo, a posse continua válida e o estado físico ONVIF é confirmado,
essa evidência pode ser entregue sem repetir Stop, janela de estabilização e
localização. A consulta de estado não renova a idade do quadro: imagem e comando
são conferidos novamente depois dela. Retorno continua exigindo até 3 pixels;
chegada, até 12. Qualquer perda dessas condições mantém a parada e a observação
completas. O traço informa `final_stop_reused`; redução da latência física ainda
precisa ser medida em campanha, sem extrapolar o resultado dos testes de software.

O diagnóstico de atenção registra `preparation_elapsed_ms`: marcos cumulativos
medidos por relógio monotônico na mesma operação, desde a preparação local até
reserva, descoberta, aquisição, parada, referência, pose e localização. Diferenças
entre marcos consecutivos medem as etapas; horários civis permanecem apenas para
correlação. Falha mantém os marcos já concluídos, sem inventar os seguintes. Esses
tempos não incluem espera anterior pelo controlador/referência nem certificam
o instante físico de exposição da imagem.

Passagens reais posteriores produziram pequenas correções mecânicas, mas não
mantiveram ciclista e pessoa em movimento centralizados. A lente Zoom mostrou
o alvo cortado na borda. Um percurso curto adicional passou com chegada de
5,81 pixels em 2,82 segundos e retorno de 1,56 pixel em 5,12 segundos; outro
percurso maior reprovou por divergência no retorno. Não há aprovação geral de
repetibilidade nem de seguimento móvel.

Foram corrigidos encerramento lento do decodificador, recusa de eventos fora da
região interrompendo o controlador, perda da posição válida durante a espera por
reaparecimento e substituição enganosa da causa de falha por reinício. A resposta
do motor não é recalculada a partir de deslocamento abaixo da resolução visual
nem transferida de uma velocidade reduzida para a velocidade normal. Respostas
de operações aprovadas podem ser reutilizadas em memória por até cinco minutos,
sob vínculo exato e limite de mudança de orientação, sem renovar sua validade por
simples reutilização. A preparação e o histórico recente de navegação são
registrados separadamente da confirmação de chegada.
Uma única ultrapassagem pequena do alvo pode receber correção, com localização
recente e dentro de 12 pixels; repetição ou afastamento continua interrompendo a
operação. Isso não altera o limite de 3 pixels para aceitar o retorno.

Testes sintéticos percorrem projeção, identidade e histórico mundial de pessoa e
carro durante rotação da câmera; inspeção de quadro com pose visual qualificada
não depende de posição numérica ONVIF estável. Isso não certifica o rastro completo
de uma notificação real nem a calibração cruzada da lente Zoom.

## Diagnóstico da atenção por eventos — 20/10/2026

A atenção simulada preserva o alvo solicitado e distingue recusa pela região,
referência indisponível, vínculo incompatível e qualificação física pendente.
Um evento observado inicialmente recusado pode ser reavaliado em atualizações
válidas; seu encerramento conserva o ciclo de vida. A confirmação de seguimento
simulado continua durante mudanças do raio na mesma referência panorâmica.

Relações espaciais aceitam a evidência geométrica de ambos os participantes na
mesma referência panorâmica e revisão, sem fabricar confiança estatística.
Localizações visuais precisam corresponder à captura individual; referências
incompatíveis e confiança explicitamente baixa continuam sem alvo mundial
qualificado. O teste integrado percorre mapeamento, rastreamento, agrupamento e
relação, além dos casos de rejeição.

A telemetria separa evento até decisão de comando até chegada verificada na fonte
selecionada. Simulação não publica latência de chegada física. Uma chegada na lente
Wide não qualifica enquadramento na lente Zoom. Estas mudanças não promovem
qualificações, não habilitam seguimento mecânico contínuo e não alteram os critérios
de reconstrução, cobertura, apontamento ou retorno.

## Edição de regiões de interesse — 12/10/2026

A assinatura de composição versão 2 preserva a calibração ao editar vértices
e centro no plano das áreas de interesse. Câmera, fonte, referências da cena,
elevação e geometria da área fora desse plano continuam protegidas. Remover
ou substituir elementos permanece uma mudança incompatível. A revisão integral
do mapa continua disponível às regras de área, independentemente desse vínculo.

Registros antigos recebem o vínculo novo somente quando a assinatura anterior,
a fonte e a referência salva ainda correspondem ao contexto atual. A migração
persiste o vínculo sem recalcular solução ou transferir verificações físicas.
Testes de API e projeção conferem preservação e bloqueios; não qualificam precisão,
cobertura ou apontamento físico. Notificações conservam trajetórias separadas
por sujeito, com lacunas explícitas, e enquadram evidências nas três vistas.
Falhas recuperadas antes da publicação conservam seus motivos no histórico
e no diagnóstico da notificação. Resize reenquadra uma seleção ainda não
navegada manualmente; os buffers de trajetória 3D são reutilizados. O orçamento
de transporte omite primeiro imagens temporárias e solicita atualização por
HTTP para metadados maiores, preservando a evidência armazenada.


## Referência estática por fonte — 12/10/2026

Fontes de vídeo podem publicar uma imagem única com geometria plana pelo serviço
de captura compartilhada, sem controle de movimento ou reconstrução esférica.
Recorte, quatro correspondências, revisão ativa e projeção da imagem salva usam
os mesmos recursos do mapeamento panorâmico. A fonte com movimento pode escolher
essa alternativa explicitamente; sua panorâmica ampliada continua disponível.

Cobertura integral significa apenas o quadro capturado. Referências estáticas
não habilitam apontamento ou navegação física. Detecções de fontes fixas exigem
identidade do quadro e geometria válida; uma fonte marcada como móvel exige
verificação visual do enquadramento para projeção ao vivo. Validação sintética
não qualifica dispositivo, precisão física nem cobertura além da imagem.

## Suspensão do processamento entre observações — 11/10/2026

A fonte pode liberar sua captura entre janelas ONVIF, preservando demanda visual
de sujeitos recentes antes da confirmação de uma ocorrência. Assim, candidatos
e veículos parados continuam sendo detectados e mapeados enquanto observados;
encerramento e expiração permitem suspender ambas as etapas. Falhas espaciais
mantêm seus motivos e não recebem coordenadas fabricadas. Essa redução não muda
calibração, geometria ou proteção de comandos. Testes de ciclo de vida e consumo
em intervalo inativo não qualificam cobertura ONVIF nem ausência de perdas físicas.

## Acesso ao mapeamento na configuração — 10/10/2026

A panorâmica pertence aos detalhes da fonte selecionada. A seção de mapeamento
oferece ações separadas para abrir a composição e abrir o mapeamento do elemento;
quando há vários elementos da câmera, a escolha é explícita. A abertura respeita
alterações não salvas e não inicia aquisição nem movimentação. Os estados de
imagem, compatibilidade, cobertura e controle continuam independentes. O novo
acesso não modifica a geometria nem os critérios de aceite físico.


## Validação visual do mapeamento — 10/10/2026

O fluxo atual substitui os seis ajustes e duas conferências descritos no histórico
abaixo. Quatro pares utilizáveis iniciam a projeção; todos os controles completos
participam do ajuste. Divergências geram avisos e a pessoa aceita explicitamente
a revisão que atende ao seu uso. A prévia de edição não persiste nem ativa dados.

Ghost points acompanham hover e consultas por clique, toque e teclado. O alvo
fixado permanece durante navegação e refinamento. Rotação muda apenas a vista.
Posições extrapoladas continuam na interface e no pipeline, identificadas por
observação; raios sem interseção não recebem coordenadas fabricadas. Textura no
chão conserva extensão finita e recortes de apresentação.

Aceite visual não habilita apontamento físico. Verificações operacionais de
posição, fonte, revisão e suporte para comandos continuam separadas. Testes
sintéticos de software não qualificam precisão física, cobertura, reconstrução
ou retorno mecânico. Os resultados físicos abaixo conservam seus limites.


## Ajuste contínuo do mapeamento — 10/10/2026

O mapeamento usa uma única tela, com ambas as vistas e ativação direta. Selecionar
um local define a edição do par; concluir sua seleção retorna à consulta sem
apagar o rascunho. Mensagens de previsão têm espaço próprio abaixo das vistas.
Alvos fixados podem ser centralizados explicitamente em cada painel, mantendo
zoom e rotação. A atualização do alvo na composição acompanha o desenho da vista
sem alterar sua área de rolagem. Estas mudanças substituem o wizard e a alternância
de vistas descritos nas entradas históricas abaixo; não mudam a geometria ou os
requisitos físicos.


## Usabilidade do mapeamento — 08/10/2026

Clique e toque curto marcam os dois lados do par; uma única confirmação salva.
Arrastar sobre um marcador usa a navegação da imagem, sem selecionar outro par.
No celular, panorâmica e composição têm alternância explícita e indicam qual
lado já foi marcado. Confirmar e cancelar permanecem fora da rolagem.

A revisão mantém os mapas visíveis, enquadrados e sem edição dos pontos.
Ativar mapeamento é uma ação explícita; editar pontos preserva a versão ativa.
Os textos distinguem rascunho salvo, mapa ativo e retorno às opções da câmera.
Essas mudanças de interface não ampliam o aceite físico documentado abaixo.

## Mapeamento de panorâmica salva na composição — 07/10/2026

A preparação da imagem fica na câmera; a composição abre o wizard de seis
pares de ajuste e dois de conferência. Sem imagem compatível, a entrada leva
à câmera e conserva o contexto de retorno. Revisão do mapa, correção dos
pares e restrição por área não exigem apontamento físico.

Novas aquisições registram uma identidade geométrica versionada, separada
da proteção operacional de captura. Mudanças de taxa de quadros, ingestão,
domínio de relógio e endereço de eventos não invalidam essa geometria.
Fonte, montagem, resolução e codec continuam significativos. Artefatos antigos
sem essa proveniência não são migrados nem declarados compatíveis por inferência.

As vistas 360 em duas e três dimensões projetam a panorâmica salva somente no
suporte validado, respeitando sua máscara, recorte de apresentação e área da
composição. A amostragem usa raios esféricos; a imagem salva é identificada
como tal e não representa vídeo ao vivo.

Ensaios locais sintéticos demonstraram oito pares, ativação, recuperação de
edição, conflito, teclado, toque e aplicação/remoção do recorte nos pixels
renderizados das duas vistas. Essas evidências não qualificam cobertura total,
precisão física, captura ou retorno mecânico. O retorno físico continua com
o estado documentado abaixo; esta mudança não altera seus critérios de aceite.

## Resposta temporal e retorno — 04/10/2026

Na revisão carregada `6a780f1b`, uma saída horizontal nominal de 0,025 por
120 milissegundos deslocou 13,19 pixels. O único retorno reservado ficou em
4,03 pixels, acima do limite de três na análise de 960×540. A estática final
foi de 0,036 pixel, com correspondências distribuídas e sobreposição de 99,29%.
O desvio já estava estável antes do Stop; não houve pulso corretivo ou repetição.

Stop e estado parado foram confirmados, a configuração nativa foi restaurada
exatamente e os presets anteriores foram preservados. A referência própria
foi conservada porque o retorno óptico reprovou. Iluminação e horário diferem
do ensaio histórico de 200 milissegundos: não há ganho mecânico proporcional
ou repetibilidade qualificados. Cobertura e acompanhamento físico dependentes
do retorno preciso continuam sem aprovação.

A remoção HTTP de preset agora aceita o nome esperado e reutiliza a proteção
de identidade existente no serviço; divergência recusa a mutação. Essa proteção
de cadastro não certifica a posição física da câmera.

## Trajetória de retorno observada — 03/10/2026

Ensaio pontual na Frente, com revisão carregada `ce0b2e87`, referência nova e
presets anteriores preservados: retorno reprovado em 9,23 pixels contra o limite
existente de três, no espaço de análise 960×540. O par final estático apresentou
0,038 pixel. A posição nativa voltou ao mesmo valor inicial; isso não comprovou
igualdade do enquadramento.

O desvio já estava estável em quatro observações antes do Stop, solicitado
6,108 segundos após o início do retorno. A espera fixa de dois segundos não é,
portanto, explicação suficiente para esta falha. Folga, quantização e posição
do eixo não reportado permanecem hipóteses. Nenhuma correção ou repetição foi
executada; Stop foi confirmado e a configuração nativa restaurada exatamente.
Cobertura e acompanhamento físico dependentes do retorno preciso continuam
sem aprovação. Novo ensaio exige diagnóstico ou variável relevante nova,
preservando os critérios e limites.

## Integridade da referência de retorno — 03/10/2026

A atualização do catálogo invalida a indicação de preset pendente ou ativo quando
seu token desaparece ou passa a outro nome. Repetir a criação com a mesma chave
também recusa um token cujo nome já diverge. Falha ao consultar o catálogo não é
tratada como remoção. O número do token e o último comando aceito não comprovam
a identidade física de uma referência de retorno.

O retorno preciso continua sem aprovação no ensaio com erro de 6,75 pixels e
limite de três pixels. Uma próxima coleta exige referência atual conferida,
controle exclusivo, revisão carregada conhecida e observação da trajetória e da
estabilidade. A espera fixa de dois segundos antes do Stop é uma hipótese a
investigar; a causa mecânica ou temporal da reprovação não está confirmada.

## Integração local — 26/09/2026

Base `0b162eb5`, sem novas capturas ou movimentos físicos. A verificação local de cobertura e sessão live encontrou 213 testes aprovados e duas falhas de publicação regional: uma reconstrução aprovada substituía o ativo, inclusive quando sua identidade óptica estava antiga. Corrigida a publicação v4 para conservar o novo resultado como candidato quando já existe geometria ativa. Reabertura e a finalização automática do cliente também preservam o ativo; a primeira publicação continua disponível. Os arquivos integrais e máscaras anteriores permanecem intactos. A regressão de API/publicação passou em 283 testes; o cenário foi ampliado para identidade atual/antiga e retorno confirmado/não confirmado.

Na atenção PTZ, observações vencidas não iniciam nem prolongam atenção; observações atrasadas conservam somente sua validade restante. Resolução lenta é reavaliada antes da aquisição de controle. Teste anterior reproduziu `FOCUSED` indevido com observação de seis segundos e timeout de cinco. Aprovação local: 40 testes do controlador, 39 de integração API/pipeline e quatro de modelos/persistência. Evidência simulada não qualifica acompanhamento mecânico contínuo.

Revisão da integração encontrou que a proteção automática precisava preservar também uma adoção deliberada: a interface agora permite comparar a imagem atual com a candidata e escolher **Usar esta panorâmica**. A seleção exige identidade e revisão esperadas, recusa conflitos, mantém a anterior e não recalibra mapeamentos. Controles de preparação ligados à imagem ativa ficam ocultos durante a revisão da candidata. Doze casos focados de API/cobertura, traduções, tipos e build aprovados; o cenário de navegador usa aplicação renderizada e imagens/transporte sintéticos, com inspeção desktop e móvel. A seleção não inicia movimento.

Aceites físicos de cobertura, rapidez de chegada/retarget e recuperação prolongada continuam **não alcançados nesta rodada**. Os resultados históricos permanecem com seus limites originais; nenhuma autorização de movimento foi presumida. A próxima prova física depende de autorização específica e cenário congelado; outras frentes da integração seguem independentes.

## Histórico anterior

Ordenação de chegada também exercitada no Chromium isolado: a função real de aceitação preserva o indicador após resposta atrasada, aceita a próxima sequência e respeita bloqueio prioritário. Nenhuma requisição de rede; navegador encerrado após o teste. A apresentação e o registro são fixtures, portanto esta prova não cobre o componente completo, a extensão servida ou movimento físico. Validação prática com o pacote recompilado continua pendente.

Validação adicional reutiliza a montagem existente de LiveSession React com renderer real, imagens sintéticas e transporte simulado: respostas tardias de sucesso e falha não desfazem chegada confirmada por consulta nem introduzem alerta indevido. Arquivo de integração aprovado após inclusão dos cenários; 47 testes locais haviam passado antes dessa ampliação. Pacote da extensão recompilado. Viewport, player, geometria observada e câmera permanecem simulados neste teste; aceite físico não é ampliado.

Observação final da versão atual: três minutos, 359/359 amostras alinhadas, ambos vídeos prontos e avançando 2652 quadros cada; nenhuma reconexão observada, erro da página ou comando físico. Amostragem de cerca de 500 milissegundos não prova todos os intervalos. Rodada encerrada antes do prazo, serviços próprios liberados; aceite de velocidade e condições adversas permanece pendente. Guia 28.13.52–53.

Corrigida perda da evidência de cadência quando o stream para entre coletas e framesPerSecond desaparece: contador de quadros decodificados pode qualificar a taxa; ausência/reset continua conservador. 20 testes de recuperação, tipos e build de produção aprovados. Nova fase de falha real recuperou vídeo em 6,580 segundos e projeção em 7,086; variação confirma que o alvo típico ainda não está aprovado. Guia 28.13.51.

Primeira reconexão de stream estabelecido agora pode começar imediatamente; tentativas posteriores preservam atraso progressivo. Falha real: espera até nova negociação caiu 1,056→0,160 segundo; vídeo útil em 5,567 segundos e projeção em 6,074. Alvo de 5 segundos ainda pendente. 17 testes de recuperação e tipos aprovados; reabertura sem instrumento teve 20/20 amostras alinhadas. Guia 28.13.50.

Recursos medidos: tempo de tarefas da página caiu cerca de 95,9% em aba realmente oculta (0,581→0,024 segundo em janelas de aproximadamente 11 segundos), com players descarregados. Não equivale a CPU total. Seis trocas de câmera encerraram as sessões antigas (410), mantendo um/dois players e um documento; heap após coleta explícita ficou em 14,25–14,57 MB, sem certificação de vazamento a longo prazo. Guia 28.13.49.

Garagem validada sem movimento na mesma interface: vídeo em 2,064 segundos, alinhamento em 3,069; 54/54 amostras alinhadas após a inicialização. Um player e PiP corretamente omitido por ausência de fonte secundária. Troca de volta à Frente encerrou a sessão anterior (410) e relocalizou sem comandos. Prova de visualização em outra câmera, não de apontamento físico da Garagem; guia 28.13.47.

Hipótese de paralelismo nas verificações anteriores ao preset foi testada e retirada por não demonstrar ganho: custo até recibo permaneceu aproximadamente 0,55 segundo. Ensaio de retorno 19,489 graus terminou em 7,447 segundos, erro 0,888 pixel. Versão anterior restaurada, 147 testes de captura aprovados; detalhes e comparação limitada no guia 28.13.46. Cota vigente 355/424, saldo 69.

Recuperação do player compartilhado agora também observa falta simultânea de pacotes e avanço da reprodução, com tolerância à taxa de quadros e sem novo timer. Falha WHEP real recuperou projeção em 6,833 segundos, contra 9,116 na comparação anterior; meta típica de 5 segundos ainda pendente. 25 testes direcionados e tipos aprovados; reabertura normal de 30 segundos teve 60/60 amostras alinhadas, sem reconexão adicional. Guia 28.13.44; nenhuma movimentação adicional.

Parar após mudança visual agora tem evidência causal: transição de movimento precedeu Stop por cancelamento, sem parada automática anterior. Encerramento observado 1,895 segundo, projeção 2,701 segundos; intenção cancelada sem chegada falsa. Gravação privada e diagnóstico em guia 28.13.43. Amostra atende teto de 2 segundos, sem certificar mediana de 1 segundo. Cota atual 354/424, saldo 70.

Parar na aproximação nativa cancelou a intenção em 1,816 segundo e recuperou projeção em 2,607 segundos, sem resultado ou pendência obsoletos. O Stop precedeu a parada automática, mas a transição visual só foi qualificada durante a limpeza posterior; não certifica ainda clique no botão após movimento visual previamente demonstrado. Dois ensaios custaram dois comandos: 353/424, saldo 71. Guia 28.13.42.

Consulta de sessão acelerada durante movimento, sem requisições sobrepostas e mantendo cadência reduzida em repouso/aba oculta. Ensaio real de 19,457 graus: controlador 6,461 segundos, projeção 6,927 segundos, erro central 0,777 pixel e um comando. Intervalo observado de consulta durante movimento: mediana 250 milissegundos. Esta amostra atende ao máximo de 7 segundos, mas não certifica a mediana de 4 segundos nem o aceite integral. Guia externo 28.13.41; cota 351/424, saldo 73.

Partida por referência nativa agora evita localização inicial duplicada quando há uma indicação recente, consumida uma única vez, mantendo parada observada e qualificação completa de chegada. Ensaio de 16,448 graus: 6,401 segundos no controlador, 7,749 até projeção, erro 1,072 pixel; rapidez ainda reprovada. Descoberta de capacidades antecipada e renovada durante observação ativa; posição, automação e configuração continuam sendo verificadas no clique. Três deslocamentos médios pelo clique normal com referências permanentes: **8,144 / 7,991 / 8,675 segundos**, mediana **8,144**, um comando por deslocamento e erros **3,390 / 0,194 / 2,984 pixels**. A descoberta/refresco no caminho crítico levou 0,28–0,33 segundo. Precisão aprovada nesses casos; rapidez em boa imagem continua reprovada (mediana 4, máximo 7 segundos). 238 testes de sessão/adaptador aprovados, sem substituição do aceite físico.

Dois pontos permanentes estão validados na Frente, separados de imagem/recorte/geometria e dos retornos temporários de aquisição. Persistência após reinício e um retarget nativo foram observados. A gestão de pontos está integrada ao painel de preparação, com catálogo, preparar, Parar e remover; build, tipos, traduções e inspeção visual aprovados. Preparo físico pela interface confirmado com dois movimentos e erro de 0,247 pixel; reabertura, remoção do ponto de ensaio e cancelamento com limpeza também observados. Causalidade/latência do botão Parar em pleno movimento ainda não certificada; regressões finais, recuperação e outras câmeras pendentes. Rodada ativa até 25/09 às 19:51:17 UTC; 355/424 comandos, saldo 69. Guia externo, seções 28.13.22–28.13.23; evidências privadas no diretório da tarefa. Nenhuma publicação nesta rodada.

Continuidade e visibilidade: 96,87 segundos com 378/378 amostras alinhadas e sem comandos durante navegação; aba realmente oculta e janela minimizada descarregaram ambos os players, com retorno alinhado em 1,513 e 1,262 segundos. Não quantifica economia de CPU nem exclui piscadas entre amostras. Falha real limitada à sessão WHEP principal recuperou quadros em 9,084 segundos e projeção em 9,337; teleobjetiva permaneceu contínua. Nova medição instrumentada levou 10,371 segundos; diagnóstico encontrou espera pelo próximo relógio após ICE disconnected. Correção no player compartilhado eliminou essa espera quando a ausência de progresso já estava comprovada: reação em 4 ms e projeção em 8,844 segundos na nova amostra. Oito testes de recuperação e typecheck aprovados. Ainda acima da meta de 5 segundos; detecção ICE levou quase 7 segundos. A comparação de quadros preservados com a referência na mesma perspectiva encontrou medianas de 0,7–1,5 pixel em pontos estáticos; as grandes bordas visuais não sustentaram erro geométrico global nem paralaxe dominante. Diferenças temporais de iluminação e veículos explicam parte importante da aparência; resíduos locais e regiões sem correspondências não estão universalmente certificados. Guia externo atualizado até 28.13.40.

**Meta vigente de rapidez:** tempos absolutos da seção 28.11 do guia externo substituem a redução percentual. Em boa imagem: medianas de 2/4/8 segundos para percursos curtos/médios/longos; tetos de 4/7/12. Em imagem degradada: medianas 5/8/12 e tetos 8/12/20. Medir clique até centralização observada e projeção atual de volta. As medições históricas de 29,266 segundos e de recuperação automática de 19,692 segundos não aprovavam essas metas; as medições atuais acima ainda não demonstram aceite. Cota inalterada.

## Histórico desta aceleração — estados e medições anteriores

Rodada encerrada dentro do prazo, serviços próprios e mídia desligados com readback. Nova janela é necessária para novos ensaios. Cota da rodada: quatro horas e 160 comandos adicionais para a Frente, até 25/09 às 15:50:32 UTC. Ledger acumulado 310/344, saldo 34. O usuário autorizou corrigir a geração e produzir novas panorâmicas/recortes quando necessário (seção 28.13 do guia), sem renovação implícita de cota. Sem mudança de firmware ou relaxamento das proteções.

Sentido de sondagem reutiliza dois movimentos originais concordantes e causalmente qualificados, próximos à orientação atual; não importa ganho antigo do motor. Medição que vence durante análise exige nova observação antes de aceitar chegada ou despachar. Leitura de JPEG passa a procurar marcadores de forma linear, preservando os bytes e todos os quadros.

Três percursos após essas correções: 29,266/23,461/29,370 segundos; mediana 29,266, 31,63% abaixo da referência histórica de 42,806 segundos. Erros de 5,575/4,694/9,994 pixels, mediana 5,575 contra 6,305 da referência. Retornos observados e sessões novas tornam os percursos aproximadamente comparáveis; não certificam posições mecanicamente idênticas nem uma distribuição da referência. A terceira chegada teve erro maior; preservar essa dispersão.

Falha tardia de WebRTC agora aciona recuperação compartilhada, e a sinalização tem timeout usando o helper existente. Reconectar renova explicitamente os players sem remontá-los durante movimento. Queda real inicialmente recuperou vídeo em 19,692 segundos. Monitoramento conjunto de ausência de quadros e conexão desconectada, reutilizando o intervalo existente, reduziu nova medição a 9,609 segundos; manual em 2,568. Dentro do teto de 10 segundos nessa amostra, mas acima da meta de 5 e sem repetição suficiente. Sinalização bloqueada recuperou pelo transporte alternativo em 8,897; retirada da falha e reconexão restauraram WebRTC em 4,004. Bloqueio interno de estatísticas/UDP do MediaMTX foi diagnosticado e permanece limitação separada: não houve atualização do binário nem reinício automático global.

Verificação: 165 testes de geometria/navegação, 128 de captura/saúde, doze de backend de captura e seis de recuperação WebRTC aprovados; typechecks e build de câmeras aprovados. Dois testes preexistentes de captura usam schema_version=1 e são recusados pelo modelo antes de atingir a captura; não contam como aprovação. Janela de cinco minutos: vídeos sem descarte e sem lacuna acima de um segundo (máximo 200,1 ms), mas duas de 299 amostras perderam a projeção por localização expirada após 3719 ms. Retarget real após recibo de movimento confirmou o último destino, erro 9,474 pixels, com oito comandos nas duas intenções e gravação inspecionada. Após redistribuir o paralelismo das mesmas comparações, nova janela de cinco minutos ficou 299/299 alinhada, sem recusa e sem lacuna acima de um segundo (máximo 198,1 ms; um quadro descartado na principal). O aceite integral continua pendente das metas absolutas e demais condições. Qualificação física conjunta comprovou movimento dos dois eixos, mas resposta diferente da soma isolada; nenhuma política automática combinada foi ativada.

Diagnóstico adicional do ciclo: 376 testes do executor aprovados após instrumentar durações, sem alterar decisões. Um pulso combinado de 0,3 segundo terminou parado e realinhado: leitura de estado após estabilidade 0,350 s, geometria 0,095 s, confirmação de quadros novos 0,272 s e gravação do replay 0,571 s. O ciclo total foi 3,874 s; não é tempo do clique completo. Próxima otimização deve preservar evidência e frescor, sem remover a confirmação visual. Preparação estática das referências será revisada na geração; o localizador já tem cache em memória, portanto não criar cache paralelo.

Gravação do replay mantém formato NPZ e todos os pixels, agora sem recompressão após Stop: benchmark alternado reduziu a mediana de 0,502 para 0,181 segundo; função real em 0,183. Arquivo cresceu de 18,8 para 27,5 MB, com limites de quadros/memória preservados. Dezessete testes de replay/diagnóstico aprovados. Backend de ensaio já usa a versão nova: quatro gravações reais em 237–284 ms. Ganho no clique completo ainda não medido.

Comparação física de velocidades 0,1/0,2 com pulsos de 0,3 segundo nos dois sentidos não mostrou ganho consistente: pan negativo 2,947/3,298 graus; positivo 2,386/2,033. Todas as operações paradas e localizadas, porém uma amostra por combinação e posições consecutivas não qualificam aumento automático. Velocidade do produto permanece inalterada.

Finalização ao vivo reutiliza a parada observada somente com mesmo quadro recente, recibo, comando, epoch, posse e configuração; falha, cancelamento ou prova vencida mantêm confirmação completa. 169 testes de sessão/câmera e 41 de parada/interrupção aprovados. Clique real: seis comandos, centro 11,608 pixels, parada reutilizada registrada e ambos os vídeos avançando após realinhamento. Controlador terminou em 21,607 segundos; alvo diferente das comparações anteriores e primeira reprojeção não cronometrada, portanto sem aceite de rapidez. Backend normal substituiu o instrumento privado.

Preparação da vista parada sobrepõe leitura de posição e localização, aguardando ambas e drenando a observação em falha/cancelamento. 150 testes de navegação/sessão aprovados. Ensaio curto classificado antes do despacho (3,732 graus): dois comandos, centro 11,148 pixels, controlador em 9,626 segundos e reprojeção confirmada em 10,790. A segunda janela inicial foi evitada, mas a meta de 2 segundos/teto 4 continua reprovada.

Evidências privadas em `~/.codex/task-artifacts/toposync/panorama-ao-vivo/aceleracao/retomada-ampliada-20260924/ciclos-20260925/`; guia externo específico, seções 28.10.3–28.10.7. Alterações locais em development, sem publicação nesta rodada.

## Histórico — comparação anterior negativa

A extensão autorizada consumiu os 37 comandos restantes; total da rodada 184/184. Comparação aproximada do mesmo alvo, com retorno observado à direção inicial e sessões novas: 42,806 segundos antes e 44,387 segundos com a candidata, nove comandos em ambos. Erros finais 6,305 e 3,710 pixels na análise de 960 pixels. Não houve ganho global demonstrado; rapidez e aceite integral continuam pendentes.

Fluxo óptico agrupado preservou exatamente máscaras e coordenadas em dezoito comparações reais, reduzindo essa etapa de 15–38 para 4–11 milissegundos. Correção fina apoiada em duas respostas consistentes foi exercitada fisicamente, mas não melhorou o tempo total. Seleção de eixo agora considera o erro angular restante previsto; a economia de um ciclo tem reprodução determinística, ainda sem comparação física equivalente. Nenhum critério de chegada ou parada foi relaxado.

Intenções podem reduzir explicitamente o limite de comandos; padrão e teto permanecem 16. Os dois últimos ensaios usaram sete: retorno chegou em 40,359 segundos; apontamento seguinte esgotou o limite em 38,884 segundos sem confirmar chegada. Parada registrada e vídeo localizado recuperado, com mensagem de apontamento incompleto. Esse resultado não aprova chegada nem representa uma tentativa completa de 16 comandos.

Verificações pertinentes: 52 testes de localização e 113 de navegação/sessão aprovados, Ruff e conferência de diferenças aprovados. Serviços próprios encerrados e ausência verificada nas portas 8100, 5174 e 9227. Sem nova aquisição panorâmica. Evidências privadas e diagnóstico final em `~/.codex/task-artifacts/toposync/panorama-ao-vivo/aceleracao/retomada-ampliada-20260924/janela-final-20260925/resultado.md`. Novos ensaios dependem de cota explícita e hipótese causal distinta; não repetir a mesma rodada para tentar obter um resultado melhor.

# Histórico — centralização demonstrada; rapidez ainda aberta, 24/09/2026

Retomada posterior à pausa, 24/09 à noite: corrigido o fallback do player compartilhado que mantinha `srcObject` da conexão WebRTC encerrada e impedia a reprodução seguinte. Timeout real passou a recuperar os dois vídeos. O serviço de mídia próprio precisou ser reiniciado para restabelecer WebRTC; a causa interna da interrupção UDP não foi determinada.

Recuperação visual agora combina propostas das duas fotometrias somente após ambas recusarem a localização, mantendo agrupamento de duplicatas/conflitos, partição independente e todos os critérios geométricos. Uma fotografia central recentemente reconhecida pode orientar a busca de outro decodificador, sem transferir pose, pixels ou identidade. A tentativa normal de fluxo óptico permanece primeira; uma escala adicional é tentada somente após insuficiência. Reconhecimento qualificado que expira na última tentativa pode desencadear uma única verificação com imagem nova; a pose vencida nunca autoriza movimento. As 65 imagens preservadas continuaram qualificadas e os invariantes de cache passaram.

Novas chegadas físicas: clique interno em seis comandos/36,469 s, erro 3,38 pixels; clique externo em dez comandos/47,171 s, erro 7,54 pixels. Os dois vídeos avançaram nos 35/35 e 46/46 intervalos amostrados. Um retarget expôs confirmação final de parada curta demais durante ajuste de exposição: a sessão passou a usar o orçamento de observação existente do scanner, preservando critérios visuais e expiração do destino. Retarget posterior, disparado após recibo de movimento aceito e antes da confirmação de Stop, concluiu com um comando antigo e três novos, erro 8,81 pixels e 62 pontos independentes de conferência. A época final lida sob a própria posse do controlador distingue a conclusão própria de um movimento externo e preservou o marcador de centro confirmado. Não há timestamps físicos certificados.

500 testes de scanner/captura/sessão passaram, além dos testes direcionados de localização e da época na interface; conjuntos históricos se sobrepõem. TypeScript e compilação da extensão passaram. Rapidez permanece sem aceite integral: ainda há reconhecimento dispendioso e confirmação entre pulsos. A gravação e os registros privados desta retomada estão no diretório externo `panorama-ao-vivo/aceleracao/retomada-ampliada-20260924/final-combined/`; o guia canônico preserva orçamento, hipóteses recusadas e os limites de cada evidência. Não há nova aquisição panorâmica.

A navegação reutiliza o controlador e o scanner existentes: adia sondagens do eixo secundário enquanto o eixo qualificado reduz o erro, e pode adaptar pulsos de aproximação até 1,2 segundo após movimento com suporte distribuído. A velocidade permanece 0,1. Ganhos são invalidados após mudança de enquadramento; pulsos ampliados exigem comparação visual prévia. Fotografia classificada para aquisição e quadro recente confirmado para navegação permanecem separados. Comparação geométrica precede a barreira final; replay NPZ continua sem perdas, com compressão nível 1 para reduzir trabalho após a confirmação.

A recuperação contextual compara referências em até quatro trabalhadores e tenta as duas formas fotométricas, original e contraste local, uma única vez cada após insuficiência. Descritores separados, raster original, recusa de ambiguidade, distribuição independente e frescor foram preservados. O detector de movimento também reaproveita a evidência distribuída contra a âncora inicial após perda transitória do rastreamento. Isso confirma somente transição; estabilidade ainda exige a janela global posterior ao Stop. Dois testes reproduziram a falha antes da correção; 79 testes do detector e 463 dos consumidores scanner/navegação/sessão passaram.

Dois novos percursos físicos noturnos chegaram: acabamento em cinco comandos/38,325 s, erro 4,49 pixels; alvo externo em 12 comandos/70,737 s, erro 1,97 pixels. Erros medidos na largura de análise 960, com pontos independentes; timestamps físicos não certificados. Retarget durante pulso observado, Parar, clique posterior e mudança externa foram exercitados nesta retomada. Marcador e indicação de centro confirmado são invalidados após movimento externo. Percursos distintos não permitem alegar aceleração causal; a rapidez continua sem aceite. Chuva atual não confirmada.

No último enquadramento, cinco minutos de MSE mantiveram a sobreposição, mas descartaram 7,64% dos quadros do principal. Reduzir a área gráfica e mudar apenas o perfil do encoder não melhorou; os dois experimentos foram revertidos. A panorâmica agora pede o contexto PTZ do player compartilhado, mantendo a fonte explícita. Na Frente, habilitada a saída WebRTC padrão pela política existente da publicação: 1280×720/15 fps. Sem transporte próprio ou alteração da fonte óptica. O plano mantém fallback e a geometria original da fonte; teste integrado confirma esse contrato.

Primeira janela WebRTC de cinco minutos: 300/300 amostras alinhadas, 360 observações qualificadas, nenhuma recusa; descarte principal 0,391%, teleobjetiva 0,300%, intervalos máximos 201,7/202 ms, sem lacuna acima de um segundo. Não é comparação com resolução constante: MSE era 1920×1080. Interrupção de oito segundos somente no publicador próprio retirou a projeção vencida, manteve a teleobjetiva e recuperou alinhamento cerca de três segundos após retomada, sem comando físico. Segunda janela de cinco minutos após reabertura: novamente 300/300 amostras alinhadas e 360 observações qualificadas, sem recusa; descarte principal 0,159%, teleobjetiva 0,340%, máximos de 168,1 ms, sem lacuna acima de um segundo. Aba oculta e janela minimizada por vinte segundos cada suspenderam players/análises e recuperaram alinhamento ao voltar, com visibilidade nativa conferida. Build e typecheck passaram; 54 testes de publicação/modelos e o contrato integrado ampliado passaram. O aceite integral permanece aberto.

Guia operacional e evidências privadas: `/Users/c/Downloads/codex-goals/toposync-panorama-ao-vivo-goal.md`, seção 28.9, e `/Users/c/.codex/task-artifacts/toposync/panorama-ao-vivo/aceleracao/retomada-ampliada-20260924/`. Saldo físico de nove comandos não permite reservar novo percurso de 16; não renovar orçamento implicitamente. Nenhuma nova aquisição panorâmica, alteração de firmware/credenciais ou comando Z. Alterações locais em development, sem publicação. Recursos próprios encerrados e portas 8100/5174/9227 livres. Readback final nativo IDLE sem valores PTZ; controlador idle/settling, geometry_safe=false, exigindo nova qualificação na retomada.

## Rodada anterior — aceite parcial

O reconhecimento nativo alimenta o rastreamento compartilhado com correspondências das fotografias originais, mantendo conferência geométrica e recusa de ambiguidade. A navegação reaproveita decisões ainda válidas sem abrir antecipadamente outra janela: a barreira de um segundo após análise e antes de cada pulso permanece. A alça das prévias foi separada da camada do player, o botão Parar ficou junto aos controles da visualização e falhas de conexão recebem orientação em português.

Na Frente, a janela corrigida gravada teve 791 localizações qualificadas e uma observação superada por uma intenção nova. O vídeo avançou nas 178 comparações entre amostras durante movimento. Um alvo curto foi confirmado com um pulso, reduzindo o erro de 30,14 para 10,28 pixels na análise de largura 960, dentro do limite existente de 12. Troca de destino, botão Parar, movimento externo, redimensionamento, navegação sem PTZ e recuperação foram exercitados. No Chrome sem emulação de foco, troca de aba e minimização reais suspenderam players e análises por 20 segundos cada, com retorno alinhado.

**Aceite integral pendente:** o alvo fora do campo atual avançou corretamente, mas não chegou antes do limite de seu ensaio; rapidez e chegada longa continuam abertas. O último teste curto foi interrompido na segunda correção e não conta como chegada. Saldo desta rodada esgotado: 23/23 comandos, 40/40 adicionais acumulados, Frente 121 cumulativos conservadores, Garagem zero. Nenhuma ampliação implícita. Guia externo específico, seção 28.8, e evidências privadas em `~/.codex/task-artifacts/toposync/panorama-ao-vivo/aceleracao/ensaio-20260924T182541Z/resultado.md`. Alterações locais, sem publicação nesta rodada.

## Preparação anterior — diagnóstico reutilizável

O localizador compartilhado conserva a decisão e suas evidências por quadro. Consultar o diagnóstico não repete reconhecimento, não renova a âncora de rastreamento e não altera o frescor. Fonte, sequência, bytes, dimensões e transformação continuam vinculando o resultado; o cache permanece limitado a quatro entradas por modelo. O retorno público não inclui as correspondências privadas.

A regressão foi reproduzida antes da correção. A conferência offline preservou as orientações das 65 imagens do conjunto anterior, sem reconhecimento repetido nas consultas ao mesmo quadro. Inicialização, continuidade da projeção e tempo de chegada ainda exigem comparação ao vivo; nenhuma velocidade, limiar geométrico ou proteção física foi alterada. Retomada e evidências no guia externo específico, seção 28.7. O aceite físico integral continua pendente.

## Histórico — retomada noturna em validação, 19/09/2026

Continuação autorizada do plano N1–N5 do guia externo específico. Prazo único: 19/09 23:51:38 UTC a 20/09 03:21:38 UTC. Quarenta comandos adicionais autorizados, **dezessete usados**; histórico anterior Frente 81, Garagem zero. Sem aquisição, commit, push ou release.

- N1–N3: 47 inputs noturnos separados em 24 de diagnóstico e 23 reservados. Reconhecimento contextual e acompanhamento de detalhes integram o localizador compartilhado, sem alterar referências, geometria, frescor ou proteções. v5: 176 testes direcionados, Ruff e replay independente de 65 imagens aprovados; acompanhamento após bootstrap com mediana 238 ms e máximo 338 ms. Esses resultados são offline.
- N4: duas janelas reais de cinco minutos com v4 tiveram 600/600 amostras alinhadas, mas início/reabertura e posição posterior ao movimento ainda oscilaram. Os vídeos continuam fluindo durante a recusa da projeção. v5 reduz trabalho inútil após perda transitória, mas sua nova abertura também reprovou continuidade. Nenhum aceite geral de estabilidade.
- Diagnóstico atual: todas as vinte referências recusam um quadro da posição final. Um candidato tem 19/20 holdouts corretos e p95 de 4,97 pixels, mas cobertura independente de 10,6%, abaixo de 20%. Manchas/reflexos amplos visíveis e correspondências concentradas; não basta acelerar nem trocar a referência. Gates preservados.
- N5 parcial: clique interno finalizou naturalmente com centro observado a 7,78 pixels, 24 holdouts e p95 de 7,43; oito comandos nos dois segmentos, parada física observada. Timestamp físico da captura não verificado; usada observação local recente. Descoberta e corrigida sequência desatualizada na interface após Stop externo: teste reproduziu antes, passou depois e primeiro clique real seguinte executou. Suite de interface: 14 aprovados, um replay privado opcional ignorado; typecheck/build aprovados.
- Redimensionar/mover/minimizar prévias e navegar sem comandos foram exercitados. Falha de observação e reconexão mantiveram vídeo bruto e recuperaram sessão. Ocultação real foi comprovada após remover emulação de foco do instrumento: cerca de 67 segundos sem análises ou consumidores; retorno com sessão nova. Substituição real chegou a 8,71 pixels, com um comando antigo interrompido e quatro no último destino. Clique externo executou três comandos, mas não chegou. Parar específico ficou inconclusivo: ocorreu encerramento de sessão, que confirmou parada física de um comando. Movimento externo coordenado não executado. A captura final do movimento interno falhou; screenshot e replays existem, vídeos anteriores são amostrados e têm lacunas declaradas.

Evidências privadas em `.toposync-data/live-panorama-validation/noite-chuva-20260919T235138Z/`: `N5-internal-final-result.json`, `N5-internal-center-confirmed.png`, `conferencia-visual.html`, `v5-spatial-support.png`, contratos, auditorias, ledgers e vídeos. Linhagem e limitações nas seções 27.5–27.16 do guia externo. Trabalho paralelo preservado; núcleo ainda sem aceite integral. Resultado final desta janela em `noite-chuva-20260919T235138Z/resultado.md`; saldo numérico não renova o prazo.

## Histórico — correção fotométrica, aceite parcial, 19/09/2026

Continuação mínima autorizada: o localizador compartilhado conserva a tentativa nativa e usa contraste local normalizado somente após insuficiência de suporte. Reutiliza OpenCV, referências e critérios geométricos existentes; não substitui resultado nativo qualificado ou ambíguo. Nenhuma mudança em viewport, player, controlador ou geometria nesta etapa.

- Seis frames reais antes recusados foram recuperados e doze positivos preservados. Regressão de contraste controlado reproduziu a falha e passa após a correção; 86 testes dirigidos e Ruff aprovados. A variante de normalizar sempre perdeu um positivo e foi rejeitada.
- Inspeção visual da fotografia recuperada no renderer existente confirmou o encaixe após corrigir somente o manifesto do teste para usar a conversão canônica dos eixos. Captura e vídeo identificados como replay; não certificam transmissão nem movimento real.
- Duas janelas reais de cinco minutos, antes/depois de reabrir: principal com 12,830/13,766 quadros/s apresentados, 0,594%/0,386% de descarte, maiores intervalos 641,6/321,5 ms. Nenhuma pausa, espera, reset ou erro. Todas as observações ficaram sem alinhamento confirmado. Continuidade da prévia aprovada nessas janelas; sobreposição positiva não aprovada.
- Cena noturna atual: no máximo 21 correspondências recíprocas entre todas as vinte referências, concentradas em portão/muro. Falta suporte independente distribuído para o mínimo existente de sessenta grupos. Três frames ao anoitecer e quatro noturnos continuam recusados. Sem pose antiga, redução de proteção ou aquisição nova.
- Corrupção HEVC histórica não reproduzida: 745 pacotes comuns idênticos entre origem configurada e relay; 734 hashes decodificados idênticos com uma thread e paralelismo automático, sem avisos. Quadros inspecionados íntegros. Não declarada corrigida.
- Redimensionar, mover/minimizar/restaurar teleobjetiva e navegar no panorama não emitiram comandos. A repetição de ocultação foi inconclusiva: a página continuou reportando `visible` apesar da troca de aba na interface nativa. Não substitui a prova anterior de suspensão.

Cota adicional autorizada nesta continuação: **40 comandos; zero usados**. Histórico Frente 81, Garagem zero. Janela máxima 21:36–23:36 UTC. Chegada externa, chegada após substituição e Parar seguem pendentes por falta de localização atual qualificada. Evidência privada: `.toposync-data/live-panorama-validation/ponytail-20260919/resultado.md`; guia externo, seção 26. Trabalho paralelo e guia da aquisição preservados; sem commit, push ou release.

## Histórico — cadência corrigida e investigação anterior

Investigação posterior sem novos movimentos físicos. O agendador compartilhado `StreamWriterBridge._run_loop` acordava a cada 100 ms, limitando saídas configuradas para 15 quadros/s a no máximo dez. Medição real anterior: publicadores principal/teleobjetiva em 9,07/9,34 quadros/s. Regressão determinística reproduziu o teto; o agendador agora considera o próximo prazo das saídas ativas, preservando a espera ociosa, a política de falha e a ausência de rajadas de recuperação.

- Nova janela real de 300,089 segundos: principal apresentou 13,443 quadros/s, descarte 2,008%, maior intervalo 399,8 ms; teleobjetiva 13,999 quadros/s, descarte 0,024%, maior intervalo 240,1 ms. Sem pausa, reset ou erro terminal. Publicadores medidos em 13,957/14,344 quadros/s; fonte, resolução e codec preservados. Fluidez aprovada nessa janela, sem transformar o limite configurado de 15 em taxa observada.
- Registro: 563/601 amostras alinhadas, 37 sem alinhamento confirmado e uma localizando. Não aprovado para continuidade total. Três quadros recusados preservados **depois** da janela também falham offline, inclusive contra todas as referências: dois candidatos chegam a somente 56/57 grupos independentes, abaixo dos 60 exigidos; os demais não alcançam o mínimo de correspondências. Reflexos/iluminação mudaram visivelmente, mas sua contribuição causal não foi isolada. Critérios e validade da pose intactos.
- Corrupção HEVC anterior não reproduzida: os 296 pacotes da origem configurada e da ingestão local foram idênticos numa gravação privada simultânea de 12 segundos. Decodificações com paralelismo automático e uma thread produziram hashes idênticos, sem erro. Isso não absolve permanentemente nenhum componente; faltam os bytes comprimidos do instante corrompido. O indicador `healthy` limpa erros quando há frame recente e não comprova integridade dos pixels; reprodução mínima preservada.
- 24 testes de agendamento/publicação/resize e cinco de publicação integrada passaram; Ruff e verificação do diff aprovados. O servidor local foi recarregado somente após prova de zero espectadores, publicadores e demanda, além da posse do processo desta tarefa. A recusa inicial da revisão automática foi resolvida com essa evidência. Instrumentação temporária removida.

Evidência privada e conclusões: `.toposync-data/live-panorama-validation/investigacao-captura-20260919/resultado.md`. Delta desta investigação: agendador e seus testes; sem mudanças geométricas. Ledger físico permanece **40/40 nesta etapa, histórico Frente 81, Garagem zero**. Sem aceite geral, nova varredura, push ou release.

## Histórico — correções e ensaio físico anteriores nesta retomada

Retomada autorizada do plano da seção 22 do guia específico. Geometria, mídia, aproximação final e recuperação corrigidas no checkout real, preservando o viewport da calibração, players, controlador, imagens e geometrias existentes. O guia da aquisição e suas cotas não foram usados nem alterados. Nenhuma nova varredura.

- Localização: agrupamento de correspondências físicas, partição estável independente, filtro compartilhado de sobreposição fixa e RootSIFT; frescor, distribuição e erro de conferência mantidos. Replays privados conservam os últimos inputs exatos após Stop, com limite de armazenamento.
- Mídia: timestamps reais de chegada dos frames brutos corrigem a cadência comprimida; o player real mantém conexões saudáveis durante renovação de credenciais e recupera falhas terminais. Janela inicial de 309 segundos: 619/619 amostras alinhadas, 0,72% de descarte principal, sem pausa/reset/erro terminal.
- Centro real interno: duas sondagens qualificadas, erro final **7,133 pixels** em análise de 960, percentil 95 independente 3,088 pixels. Imagem bruta e resultado confirmados; não foi promovido apenas pelo marcador na tela.
- Exterior e retarget: corrigida a visita desnecessária a referências intermediárias quando o raio final já está visível. Primeiro alvo externo terminou no teto de 16 comandos. No ensaio seguinte, o primeiro destino foi substituído após seis comandos e parada observada; somente o segundo continuou. A guarda encerrou a sessão no décimo comando, última medição 19,50 pixels. **Sem chegada aprovada** para esses casos.
- Stop: a guarda solicitou parada, mas a primeira observação ficou sem prova por quadros repetidos e lacuna de captura. Sessão bloqueada, sem relaxar proteção. A revisão automática impediu reconectar antes de nova evidência. Posteriormente 47 quadros em seis segundos, 15 imagens distintas, deslocamento máximo 0,064 pixel e controlador estável permitiram reabertura. O botão Parar não recebeu aceite físico nesta rodada.
- Movimento externo: um pulso coordenado pelo controle manual existente mudou a cena; a projeção se atualizou e o controlador retornou estável. A interface também observa a época do controlador para detectar pulsos que terminam entre consultas. Reconexão limpa marcador, intenção e respostas da sessão anterior.
- Navegação e painéis: zoom/arraste, redimensionamento e minimização exercitados sem intenções PTZ. Chrome real oculto por 55 segundos: dois players suspensos, zero análises novas após o trabalho em voo, zero comandos. O navegador embutido de automação não representa corretamente esse ciclo de visibilidade.
- Janela posterior após movimento/reabertura, sob carga de CPU concorrente: 328,5 segundos, 641/658 amostras alinhadas e descarte principal de 9,31%. **Não aprovada** para estabilidade/fluidez. Não substituir esse resultado pelo primeiro enquadramento favorável.
- Chrome real após recuperação, sem a carga paralela anterior: 370,503 segundos, 742/742 amostras alinhadas e 397 localizações aceitas; zero comandos, pausas, resets ou erro terminal. Descarte principal de 5,174%, ainda acima do objetivo de 5%; teleobjetiva sem descarte. Maior intervalo de apresentação 519,6 ms. Registro aprovado somente nessa janela, fluidez geral ainda sem aceite.
- Falha de conexão provocada somente no consumidor desta tela: recuperação de vídeo e alinhamento em 3,235 segundos, sem comandos. Reabertura final com a instrumentação temporária removida manteve os dois vídeos ativos e descartou o marcador anterior.
- Qualidade da imagem ainda reprovada: blocos coloridos já aparecem no frame 3840 × 2160 do hub, antes de publicador, navegador e projeção. O decodificador registra erro HEVC, embora o indicador agregado diga `healthy`. O trecho localizado é captura/ingestão/decodificação; ainda não se determinou qual desses componentes origina a corrupção. Fotografias e métricas preservadas, sem reduzir resolução nem alterar a configuração para ocultar o defeito.

Ledger da retomada: **40/40 comandos contabilizados**, histórico Frente 81, Garagem zero. O comando final interrompido/pending foi contado conservadoramente. Não emitir outros movimentos nesta etapa. Permanecem sem aceite completo: estabilidade sob carga, fluidez e qualidade da imagem, chegada de alvo externo, chegada após retarget e botão Parar durante movimento. Testes simulados não fecham essas lacunas. Leitura final às 20:45:13 UTC: `IDLE`, época 35, sem operação; qualificação geométrica `settling/geometry_safe=false`. A evidência anterior de parada não deve ser promovida a autorização atual para outro movimento.

Verificações direcionadas aprovadas: 69 testes de navegação/sessão após as correções mecânicas; 14 do localizador, com controles de deduplicação, partição e replay; 17 de publicação/cadência/recuperação; 13 cenários de interface e dois do player com H.264/MediaSource reais. Um cenário opcional com fotografia privada foi omitido. Tipos e builds aprovados, com avisos existentes de tamanho de bundles. As suítes se sobrepõem a rodadas anteriores; não somar contagens.

Evidências privadas: `.toposync-data/live-panorama-validation/correcao-20260919/`; índice `resultado.md`, ledger `physical-manifest.json`, manifesto final `final-source-manifest.json`, resultados e replay em `physical/`, janelas passivas e resumo de suspensão do Chrome. `fluxo-centralizacao-capturas.mp4` contém **14 capturas amostradas ao longo de 20,363 segundos**, com os intervalos preservados e dois segundos de retenção final; não é filmagem integral do movimento. Alterações locais revisáveis, sem push ou release.

## Histórico — investigação e plano anteriores desta mesma meta


Plano de correção e lista operacional preparados na seção 22 do guia externo específico: dez tarefas, dependências e marcos de geometria, relocalização, player real, interação e aceite físico. Esta etapa foi apenas de planejamento. `tasks/plan.md`, `tasks/todo.md` e o guia da aquisição permanecem preservados; orçamento e aceite não foram renovados pelo plano.

Investigação posterior reproduziu a alternância com os bytes originais, sem navegador ou câmera. A partição de ajuste/conferência por índice (`% 5`) muda quais correspondências falsas recebem rejeição robusta: o mesmo relógio embutido e o mesmo ponto ruim do primeiro plano estão na conferência do frame recusado e no ajuste do aceito. Reordenar o mesmo conjunto de pontos inverte o resultado. Também há dois descritores do mesmo ponto divididos entre ajuste e conferência. A reconstrução já exclui sobreposições fixas, mas o localizador não reutiliza esse tratamento. Só retirar o relógio não resolve: o percentil 95 ainda fica em 19,84 pixels. Diagnóstico e reprodução mínima privados em `.toposync-data/live-panorama-validation/pratico-frente-20260919/diagnostico/diagnostico.md`; guia externo, seção 21. Nenhuma correção de produto nem novo movimento nesta investigação. A causa exata dos descartes MSE e dos frames recusados durante os pulsos continua aberta; fotografias posteriores não substituem esses frames.

Uma nova observação real da Frente, entre 17:10:58 e 17:14:39 UTC, contradisse o aceite geral de estabilidade anterior. Em 221 segundos, com a aba visível em todas as 885 amostras e zero comandos físicos, ocorreram 67 mudanças de estado. Houve 170 recusas de localização e 59 registros aceitos nas respostas instrumentadas. A projeção encaixa visualmente quando aceita, mas desaparece repetidamente e volta à prévia bruta. O player principal também apresentou espera frequente, descarte de frames e uma reinicialização de mídia. O tempo interno de reprodução não deve ser interpretado como atraso de captura: os relógios nas imagens preservadas estavam próximos do horário da observação.

Evidências privadas novas: `.toposync-data/live-panorama-validation/pratico-frente-20260919/observacao-passiva-completa.json`, `resumo-passivo.json`, `frame-unlocalized.jpg`, `frame-localized.jpg`, capturas em `gravacao/` e `oscilacao-real.mp4` (sequência de dez capturas, espaçadas aproximadamente três segundos). Os frames recusado e aceito, com relógios 14:13:29 e 14:13:30, mostram o mesmo enquadramento. A perda repetida de registro está confirmada; a causa exata da recusa geométrica e da cadência MSE ainda precisa de diagnóstico localizado. Não ampliar validade da pose nem reduzir critérios para ocultar o problema.

Após autorização explícita para até 32 comandos adicionais, no máximo 16 por destino, os dois cliques reais foram executados na interface. O alvo interno (base do poste à direita) e o externo (trecho da via à esquerda) emitiram três comandos cada. Ambos terminaram com `panorama_visual_localization_failed`, sem centralização certificada. A câmera respondeu e as seis paradas foram observadas; o giro para a esquerda no segundo caso foi confirmado nas imagens, mas não alcançou o centro solicitado. Um clique preliminar à esquerda foi interceptado pela prévia flutuante que apareceu sobre o ponto e não gerou intenção física.

Nas janelas de 22,637 s e 24,663 s, o vídeo principal nunca pausou, não reiniciou e manteve `readyState >= 2`; ainda houve 140/219 e 173/239 frames reportados como descartados. Continuidade da prévia foi observada; fluidez e centralização permanecem reprovadas. Os seis movimentos tiveram transição visual, estabilização e confirmação do quadro final. A falha está localizada na relocalização após o movimento, não na entrega do clique ao controlador. A razão geométrica específica ainda exige diagnóstico com imagens preservadas, sem afrouxar critérios.

Ledger atualizado: base Frente 35, acréscimo 6, total 41; teto autorizado desta rodada 32 adicionais, 6 usados. Rodada encerrada após os dois destinos, sem novos movimentos por repetição. A câmera reportou `IDLE` às 17:31:49 UTC; o controlador ainda indicava `motion_state=settling` e `geometry_safe=false`, sem promovê-lo a qualificação geométrica. Evidências e relatório: `.toposync-data/live-panorama-validation/pratico-frente-20260919/cliques/resultado.md`, resultados físicos, instrumentação, fotografias e `clique-dentro-capturas.mp4` (10,56 s, capturas amostradas do trecho final, não gravação integral). O serviço paralelo de poses confirmou uso exclusivo de replay, sem câmera física/PTZ compartilhado. Nenhum código, panorama, recorte, credencial ou firmware foi alterado neste novo ensaio. Guia externo atualizado na seção 20; aceite atual permanece aberto.

## Evidência histórica anterior — alcance limitado aos ensaios descritos

Implementação e contratos em [Panorâmica ao vivo](panoramica-ao-vivo.md). O modo reutiliza `NavigableViewport`, o player e os transportes do host, o modelo esférico Brown/racional, o localizador de referências e o controlador PTZ existentes. O seletor superior escolhe a câmera panorâmica; o recorte salvo é automático; as prévias principal e de teleobjetiva são redimensionáveis, e a segunda só aparece quando há fonte real. Gestos do viewport e do PiP não comandam PT nem zoom óptico.

- A causa residual da piscada foi isolada: uma resposta visual `unlocalized` apagava imediatamente uma pose recente mesmo quando o comparador global confirmava a mesma vista. A pose agora sobrevive apenas dentro da própria janela curta de frescor, com mesma época e imagem global compatível; a comparação não renova a pose. Movimento, identidade nova, expiração e erro terminal continuam invalidando.
- Observação final: 137,6 s, 550/550 amostras em `Vídeo alinhado`, zero alternâncias, pausas, `stalled`, `emptied`, erros ou comandos. Houve 890 `waiting` e 889 `playing` no MSE, confirmando que a saúde do transporte não foi ocultada.
- Centralização física: sessão `ba1aa3ba89064afd8a9c428aa0a24829`, sequência 4, três comandos, `visual_aim_verified`, erro final 1,58 pixel em 960 pixels e percentil 95 de validação 3,69 pixels.
- Retarget físico: sessão `5596d5f449744d45b1bc317928ac74e8`. A sequência 1 já estava em `moving`, recebeu a sequência 2 como pendente e terminou `superseded` com zero comandos e sem resultado. Somente a sequência 2 executou três comandos; confirmou centro com erro 10,04 pixels, 26 correspondências e percentil 95 de 4,20 pixels. A prévia bruta avançou por 13,6 s, sem pausa nem queda abaixo de `readyState=2`; o resultado antigo não apareceu.
- Ledger cumulativo: Frente 35/40 comandos; Garagem 0/40; um piloto usado. Nenhuma nova aquisição ou varredura, nenhum firmware, credencial, recorte ou panorama alterado. O enquadramento final foi preservado.
- Validação final: 473 testes Python, seis testes Node, typechecks da extensão, frontend e API de plugins, builds do frontend e da extensão e oito cenários Playwright aprovados; um replay opcional com fotografia privada permaneceu ignorado. O navegador cobriu gestos sem comandos, espera breve e falha terminal, retarget, última intenção, Stop, movimento externo, ocultação/retorno, reconexão e troca de referência.

Evidências privadas: `.toposync-data/live-panorama-validation/validacao-20260919/aceite-fisico.json`, `estabilidade-final-137s.json`, `real-frente-preview-and-telephoto-final.png` e gravações em `.toposync-data/live-panorama-validation/ui-results/`. O movimento causado pelo clique teve aceite físico; a reação a movimento iniciado externamente foi validada de forma integrada, sem gastar outro comando físico dedicado. Plano, execução e decisões estão no guia externo `/Users/c/Downloads/codex-goals/toposync-panorama-ao-vivo-goal.md`. Os estados e limites da aquisição abaixo permanecem históricos e separados.

---

# Checkpoint atual — calibração assistida, 18/09/2026

- Simulação adicional solicitada: oito pontos preenchidos pela interface, conclusão/ativação e três locais independentes projetados nos dois sentidos. Cenário sintético aprovado; erro máximo 1,423 mm no chão idealizado e 0,0109 pixel no sentido inverso. Mais 53 testes de processamento/localização aprovados. Não certifica a Frente real. Relatório: `tasks/calibracao-assistida/simulacao-completa.md`.

- Uma entrada “Calibrar câmera” no editor. A panorâmica compatível abre diretamente o assistente; rascunhos retomam as marcações. Sem imagem compatível, a preparação permanece no assistente e continua após validar a imagem publicada; captura exige ação explícita.
- Seis pontos de ajuste válidos, dois de conferência independente e “Concluir calibração”. Revisão, pontos extras, desfazer e diagnósticos ficam recolhidos. Resultado concluído compacto; apontamento físico é uma ação separada.
- Retomada idempotente valida composição, elemento, fonte, artefato e revisão. “Revisar calibração” cria rascunho separado, sem editar o ativo ou reutilizar o registro anterior protegido. Ativação e restauração mantêm os controles de conflito. Vistas antigas e trabalho mecânico paralelo preservados.
- Validação: 42 testes da API, 24 testes Node e 16 cenários Playwright aprovados; typechecks da extensão, frontend e plugin API aprovados; bundle da extensão compilado (aviso de tamanho já existente). Testes usam câmera sintética, não certificam cobertura nem apontamento físico.
- Chrome real: Frente Reolink abriu diretamente a panorâmica 4096 × 2048 e recuperou o par pendente do navegador. Nenhum ponto foi confirmado, nenhuma calibração ativada, nenhuma captura ou movimentação solicitada. Comparação do arquivo de configuração antes/depois: idêntico.
- Instância local reiniciada com autenticação normal, após verificar ausência de capturas em andamento. Evidências privadas: `ignore/calibracao-assistida-20260918/`. Plano, tarefas e validação: `tasks/calibracao-assistida/`.

---

# Histórico — navegação reutilizável, 18/09/2026

- `host.ui.NavigableViewport` disponível para conteúdo DOM, imagens, SVG e canvas. A planta compartilha os cálculos de rotação, arraste e zoom; suas ferramentas especializadas foram preservadas.
- Integrado na prévia de configurações, imagem de mapeamento e editor da área útil. Roda ancorada no cursor, arraste, pinça, teclado e ajuste à área. Navegar preserva as coordenadas; marcadores mantêm alvos de 44 pixels.
- Redimensionar após navegar conserva centro e escala absoluta. Botões, pontos e recorte continuam editáveis; dois dedos cancelam somente o gesto de edição em andamento. Previsões temporárias desaparecem ao iniciar navegação.
- 24 testes Node e oito cenários Playwright focados aprovados, incluindo mapeamento completo sintético, teclado, previsão bidirecional, cancelamento de recorte por pinça e payload canônico do recorte. Typechecks e builds aprovados; avisos de tamanho de bundles permanecem.
- Chrome real confirmou zoom pela roda, arraste e ajuste na Frente; editor abriu e fechou sem salvar. Compilação final recarregada. Sem novas capturas, comandos físicos, mudanças no recorte salvo ou no mapeamento real. Backend mecânico e trabalho paralelo preservados.
- Plano e evidências: `tasks/navigable-viewport/`. Contrato de reutilização: `docs/ui/navigable-viewport.md`. Esta entrega de interface não certifica cobertura nem retorno físico da câmera.

---

# Histórico — publicação integrada, 18/09/2026

- Reinício e tomada da instância expressamente autorizados pelo usuário nesta tarefa. Backend anterior 92014 encerrado; backend 29093 serve a porta 8100 a partir do checkout, com autenticação normal. Evidências e backup privado em `ignore/panorama-publication-restart-20260918/`.
- Comparação com `runtime-r07`: 37 arquivos Python idênticos; única diferença de backend é a publicação automática em `source_panorama.py`. Trabalho mecânico paralelo preservado. Nenhuma nova aquisição, montagem ou comando de movimento emitido nesta etapa.
- Frente: abertura autenticada promoveu `6c3a151fc83a4ccaacaac2ba4fa292b2` a ativo, preservou `0e436fe302b24d73a0c36a2d8737c370` como anterior e removeu a candidata. Revisão do ponteiro 77. Chrome confirmou a imagem nova 4096 × 2048 no editor e o botão “Usar panorâmica salva” habilitado; calibração existente preservada.
- Interface concluída compactada também quando existe retorno pendente: cobertura parcial e retorno não confirmado continuam explícitos; resultados detalhados e remontagem ficam em “Detalhes”. Isso não aprova cobertura nem apontamento.
- Validação: 274 testes de backend, três cenários Playwright (incluindo parcial com retorno pendente e promoção legada), três testes de traduções, typecheck e build aprovados. Confirmação adicional no Chrome real e configuração persistida em `verification.json`.

---

# Histórico — Corredor, continuação encerrada em 18/09/2026

- Uma aquisição autorizada e executada (1/1), dentro da janela 18:20:38–18:50:38 UTC. Tracking e patrulha desligados por confirmação humana; nenhuma configuração alterada pelo agente. Nenhuma operação nas outras câmeras.
- Revisão congelada 07, política 4; 38 hashes conferidos antes da captura. Código e trabalho paralelo preservados, sem nova correção ou repetição de testes válidos.
- Trabalho `9e309c08674c4ddb9395d048389d73a2`: referência e apoio inferior, duas fotografias, nenhuma faixa completa. Primeiro bloqueio: confirmação final do segundo tilt recusada por `fresh_frame_unavailable` / `endpoint_identity_unverified`, com troca de transporte e identidade de captura. Houve movimento observado; não é prova de ausência de efeito mecânico.
- Integral parcial `4e18a18380914c81b10c0bee5657ec26`, 4096×2048, máscara, originais e geometria preservados; reaberto pelo endereço do próprio Toposync. Artefato ativo anterior preservado; seleção do candidato no painel principal não demonstrada.
- Aquisição incompleta; reconstrução em revisão; referência preservada e estreito acréscimo inferior, sem expansão bilateral. Parada observada no encerramento; retorno pendente; controlador posteriormente UNKNOWN / geometry_safe=false. Sem aceite de cobertura ou prontidão.
- Resultado: `/Users/c/Downloads/codex-goals/toposync-panoramica-evidencias/20260918-corredor/resultado-corredor.md`. Ledger e validação no mesmo diretório. Rodada encerrada sem segunda aquisição ou nova investigação.

---

# Histórico — emenda de 18/09/2026

Guia canônico: `/Users/c/Downloads/codex-goals/toposync-panoramica-goal.md`.
Resultado e evidências: `/Users/c/Downloads/codex-goals/toposync-panoramica-evidencias/20260918-emenda/resultado-emenda.md`.

- Rodada adicional: 14:54:55–16:54:55 UTC, sem renovar limites por retomada. Ledger separado; Térreo 2/2, demais 0/1.
- Revisão07: qualificação existente de ausência de efeito precede análise tardia dispendiosa; teste de regressão e verificações direcionadas. Térreo exerceu a localização06, mas não adquiriu cobertura inferior/bilateral. Cinco originais preservados, integral parcial `b5a057bfb8b14587ab9221f387558f58`, reconstrução em revisão, parada observada e retorno pendente.
- Corredor depende da confirmação dos modos no aplicativo; Quintal recusou conexão TCP ONVIF. Garagem e Frente anteriores preservadas, sem nova captura. Não há aceite global.
- Trabalho paralelo de interface/publicação do usuário preservado. Backend local usa snapshot externo07 explícito; não transportar aprovação para mudanças do checkout que não foram executadas.

---

Histórico preservado abaixo:

# Checkpoint — pronto para aceitação física

15/09/2026. **Nenhuma câmera acessada ou movimentada nesta etapa. Nenhum processo do produto reiniciado. Nenhuma cobertura aprovada fisicamente.**

- Emenda autorizada registrada no contrato (§5 e §9): não procurar novamente o quadro histórico ausente. Causa visual da recusa histórica da Garagem desconhecida; reprodução negativa histórica não aprovada.
- Revisão base: `0ca8d6bc0b61ad1e746a9c59b7476c6cda087cf3`, com alterações locais preexistentes preservadas. Nenhum commit, staging ou reversão. Inventários antes/depois e hashes em `ignore/coverage-implementation-20260915/`.
- Implementação: `panorama_coverage.py` (novo), `panorama_region.py`, `panorama_scan.py`, `source_panorama.py`, `plugin.py`; interface em `types.ts`, `CameraSourcePanoramaSection.tsx`, `sourcePanoramaTranslations.ts`; testes em `tests/test_camera_panorama_coverage.py`. Documentos: contrato emendado, decisão, este checkpoint e `protocolo-aceitacao-fisica.md`.
- Política 4: referência integral → inferior → semente lateral → lado oposto → extensão lateral restante. Recusa local só permite outra região após localização qualificada. Ledger cumulativo v3, 24 fotos/30 comandos/420 s, reserva 5/150; sem retomada automática da rota interrompida. Históricos v1–v3 preservados.
- Primeiro par recusado conservado sem perdas (NPY), identidades/métricas/comandos, até 64 MiB de imagens e 1 MiB de metadados; indisponibilidade explícita ao exceder. Matcher, critérios geométricos, executores e reconstrutor preservados.
- Validação final: **70 testes direcionados passaram**, 702 fora do escopo, em `tests-final.txt`; TypeScript da extensão passou, `typecheck-result.json`. Inclui 28 casos da nova cobertura, publicação/recorte, incerteza, orçamento real de `_move`, localização, versões anteriores e guards de geração/frescura. Entradas de trajetória são simuladas. O teste positivo com originais da Garagem foi executado, não pulado. `unchanged-components.json` compara os símbolos reutilizados com o baseline anterior às edições.
- Montagem pronta e percurso concluído não aprovam cobertura. Integral, máscara, metadados e geometria seguem o formato existente; ativo anterior permanece e o novo fica candidato. A primeira publicação pode ser parcial explicitamente.
- Próximo passo único: [protocolo de aceitação física](protocolo-aceitacao-fisica.md), uma Garagem e uma Frente, somente após qualificação operacional. Pendências: cobertura nova bilateral/inferior real, preservação das regiões úteis, localização entre visitas, orçamento físico, coerência visual, publicação/reabertura e estados de parada/retorno/controlador. Não iniciar esse protocolo nesta etapa.
# Continuação noturna de 19/09/2026 — localização e sobreposição

Guia desta execução: `/Users/c/Downloads/codex-goals/toposync-panorama-ao-vivo-goal.md`, seções 27.5–27.9. Janela única de 23:51:38 UTC a 03:21:38 UTC; quarenta deslocamentos adicionais, ainda zero consumidos neste checkpoint. Esta continuação não modifica o contrato nem o guia da aquisição.

- N1 preservou 47 inputs reais da Frente à noite, com piso molhado e flare variável: 24 de diagnóstico e 23 reservados. Fotografias panorâmicas e modelo permanecem imutáveis.
- N2 isolou a falta de correspondências confiáveis entre dia/noite. Maior resolução e AKAZE reprovaram os gates originais; DISK/LightGlue recuperou suporte contextual usando ONNX Runtime já existente, sem nova dependência de pacote ou envio de imagens.
- N3 aprovado offline: 175 testes direcionados e 65/65 imagens do replay v3 qualificadas, incluindo 18 positivos diurnos. Acompanhamento noturno após identificação inicial: mediana 355 ms, máximo 697 ms. Contratos anteriores rejeitados permanecem preservados; nenhum limiar de erro, holdout, cobertura, ambiguidade ou frescor foi relaxado.
- N4 em observação real: primeira sobreposição noturna renderizada no navegador, com referência em cinza, vídeo em cores e teleobjetiva real. Ainda não equivale ao aceite das duas janelas prolongadas nem ao aceite físico N5.

Ligação compartilhada em `extensions/cameras/src/toposync_ext_cameras/processing/panorama_localization.py` e `panorama_features.py`. O fluxo óptico bidirecional existente foi extraído de `panorama_stability.py` para `panorama_correspondences.py`; cada quadro reajusta a orientação contra pixels das fotografias originais, mantendo âncora fixa e conferência independente. Âncoras válidas são medidas antes do reconhecimento custoso; perda de suporte exige relocalização. O seletor existente `target_reference` acrescenta no máximo uma fotografia original mais central, mantendo as alternativas na verificação de ambiguidade.

Artefatos privados: `.toposync-data/live-panorama-validation/noite-chuva-20260919T235138Z/`, em particular `benchmark-contract-v3.json`, `benchmark-results-v3/validation.json`, `reload-proof.json` e `live-aligned-start.png`. Job local-worker `6526e1fbc92b4ce3b5dac79ae0b43745` concluído com validador aprovado e auditoria independente. Nenhum teste offline certifica deslocamento físico.


Observação final desta retomada (24/09/2026): 300/300 amostras alinhadas durante cinco minutos, sem recusa de localização e sem intervalo de apresentação superior a um segundo nos dois vídeos. Janela de execução encerrada pelo prazo original, serviços próprios desligados. Rapidez permanece sem aceite; a próxima validação física depende de nova janela autorizada, preservando os gates existentes.

Retarget real após preparação paralela e reutilização estrita da chegada: intenção superada terminou parada com confirmação completa; vencedora terminou com centro9,125px e projeção inspecionada. Oito comandos,32,361s até término do controlador; rapidez ainda não aceita. Regressão não equivale a continuidade quadro a quadro. O primeiro comando já usou resposta da sessão (correção0,6s); próxima otimização deve qualificar aproximação ampla e evitar perda de informação útil entre intenções, sem outro cache paralelo nem extrapolação entre câmeras. Guia externo28.13.8.

Hipótese de aproximação nativa qualificada em dois ensaios privados: retorno por preset próprio após afastamentos de5,2 e13,3graus, primeira transição visual0,64/0,60s, retorno com localização4,06/3,87s e erros0,64/0,92px. Presets temporários removidos com confirmação; projeções posteriores inspecionadas. Não é medição de clique completo nem recurso habilitado no produto. Associação durável entre destinos nativos e geometria da referência passa a ser candidata prioritária para aproximação inicial; ainda exige propriedade/invalidação, conservação óptica, outro eixo/diagonal e retarget/Parar qualificados. Guia28.13.9.

Leitura opcional de coordenada nativa de zoom adicionada ao adaptador existente, sem normalização ONVIF/ampliação e sem custo novo no polling normal;21 testes aprovados. Retorno diagonal por preset temporário observado em3,78s incluindo localização, erro0,52px e coordenada nativa de zoom conservada. Preset removido. Inventário não oferece revisão/coordenadas do preset: conferência de nome/token não certifica posição imutável. Integração durável e retarget nativo permanecem pendentes (guia28.13.10).

Contrato opcional de conservação de zoom em destinos: absoluto envia apenas pan/tilt mesmo sem zoom/telemetria; preset protegido guarda e compara leitura óptica, com verificação posterior explícita exigida. Padrão da aquisição preservado.150 testes de captura/adaptador aprovados. Ainda não integrado ao clique nativo nem carregado no backend de ensaio; guia28.13.11.

Trecho `VisualNavigator.approach_reference` implementado com orçamento, persistência antes do comando, cancelamento e prova geométrica/óptica após parada.160 testes de navegação/sessão aprovados. Ensaio real desse trecho:4,80s e erro0,06px; Parar pela interface durante recall nativo encerrou sem chegada e removeu preset temporário. Associação durável, seleção no clique e retarget entre destinos nativos ainda pendentes; guia28.13.12.

`VisualNavigator.aim` compõe opcionalmente aproximação nativa e refinamento do alvo final;178 testes de navegação/sessão aprovados. Ensaio real com alvo2graus ao lado do ponto: retorno nativo mais um pulso pan0,12s,6,98s, erro1,22px, zoom nativo conservado, preset removido e imagem alinhada inspecionada. Seleção/persistência de pontos e clique completo ainda pendentes; guia28.13.13.

Rodada encerrada antes de15:50:32UTC para limpeza verificada: processos próprios e listeners8100/5174/9227 ausentes, nenhum MediaMTX remanescente e seis presets temporários removidos. Ledger310/344,34 não usados; Goal não concluída. Próxima etapa é propriedade/persistência dos pontos na preparação e seleção no clique, seguida de aceite completo; guia28.13.14.

### Fundo histórico atualizado na sessão — implementação inicial

O ao vivo possui uma camada temporária de fotografias localizadas, em cinza sob o vídeo colorido, reutilizando o viewport e o shader óptico existentes. Duas observações distintas com avanço de mídia e geometria estável qualificam a atualização; identidade da sessão, intenção, época, movimento e bloqueios continuam obrigatórios. A fotografia é copiada antes da localização assíncrona. O atlas não alimenta o localizador nem modifica panorama oficial, cobertura, calibração ou inversão de cliques.

Há indicação histórica, horário da última atualização e restauração do fundo original. Reconectar preserva as fotografias; trocar câmera/fonte/revisão ou reabrir descarta a camada. Dimensões limitadas, sem fila de fotografias ou player adicional. Atualização do mesmo enquadramento tem frequência limitada e continua exigindo qualificação visual.

Validação offline: 17 testes direcionados e 2 testes em navegador isolado aprovados, tipos e build da extensão aprovados. Verificados composição A → B → A, máscara/emenda, descarte, resposta atrasada durante movimento, restauração, reconexão e reabertura. Não certifica movimento físico, fluidez no produto, memória do processo ou melhora de precisão no mundo real. Aceite com imagens reais e condições adversas permanece pendente, assim como eventual melhoria de referências baseada em observações reservadas. Detalhes operacionais e evidências privadas permanecem no guia externo, seção 29.7.

O descarte de uma candidata invalida também sua resposta assíncrona em voo. Regressão adicional cobre perda e retomada do vídeo na mesma época: resultados anteriores à interrupção não podem compor o próximo par de fotografias confirmadas. Controle negativo, retirando a proteção somente em memória, reproduziu a atualização indevida; com a proteção, o teste passou. Detalhes no guia externo, seção 29.8.

Teste de visibilidade aprovado com o componente montado: ausência de novas localizações durante ocultação, preservação do histórico e rejeição da resposta anterior à pausa; a nova região exige duas observações após a retomada. Isso não mede consumo real de recursos ou minimização do sistema operacional. Guia externo, seção 29.9.

### Recuperação de transição óptica na aproximação nativa

A troca de destino durante deslocamento noturno revelou perda de transição sob borrão e distorção óptica. A aproximação nativa agora pode reutilizar o matcher contextual carregado e a calibração vinculada para estimar a rotação entre dois quadros observados. Essa evidência estabelece apenas deslocamento: não fornece pose de chegada, não usa o alvo pedido e não dispensa nova janela de estabilidade, Stop ou confirmação final. Sem modelo carregado ou suporte independente suficiente, permanece a rejeição.

Validação determinística: 412 testes de localização, estabilidade, navegação e sessão; 380 testes do scanner. No replay integral da falha, a recuperação reconheceu transição e estabilidade onde a versão anterior rejeitava ambos. Aceite físico da correção, resposta rápida ao retarget e avaliação de consumo por ação continuam pendentes. Evidências e orçamento no guia externo, seções 30.3–30.4; não declarar aceite integral por esse replay.

Ensaio real posterior exercitou `calibrated_transition` durante troca de destino: o alvo substituído não publicou chegada; o último alvo foi confirmado com erro de 1,43 pixel em análise de largura 960. A projeção levou 13,4 segundos após o segundo clique, portanto rapidez continua pendente. A ocultação real suspendeu os players e reduziu CPU do navegador; na retomada, vídeo ativo foi observado na amostra de dois segundos e alinhamento na de quatro segundos. Medições locais não certificam hardware menor nem memória em uso longo. Artefato transitório de decodificação na prévia permanece aberto. Detalhes e limitações no guia externo, seção 30.5.

Quando a localização expira um quadro após parada observada, a navegação reutiliza a verificação de continuidade do endpoint para obter imagem nova antes de localizar novamente. Mudança de cena mantém a requalificação completa; falha, ambiguidade e frescor continuam impedindo movimento. Validação: 168 testes de navegação e seis testes direcionados do scanner aprovados. Redução de latência no hardware ainda não medida; guia externo, seção 30.7.

O observador de movimento verifica cancelamento enquanto a análise visual está em andamento e pode solicitar Stop antes de ela terminar. A operação aguarda o encerramento dessa análise e descarta seu resultado obsoleto antes de liberar controle; confirmação física continua obrigatória. Regressão: 661 testes de scanner, navegação e sessão aprovados, incluindo análise deliberadamente bloqueada durante retarget e cancelamento. Latência física dessa alteração ainda pendente; guia externo, seção 30.9.

Essas correções foram exercitadas posteriormente no hardware; ganho global de rapidez ainda não aprovado. A candidata seguinte mantém controle, captura e bloqueio da referência durante a sequência serial de destinos pendentes. Somente recibo de Stop ainda atual e observação recente permitem estender a parada anterior; falha de continuidade mantém qualificação completa. Encerramento, revogação, falhas e cancelamento liberam os recursos. 314 testes de sessão/navegação aprovados; validação física dessa continuidade ainda pendente. Guia externo, seções 30.14–30.18.

Ensaio físico posterior confirmou retenção de controle e continuidade do Stop entre intenções: preparação do segundo destino em 0,481 s, centro final com erro de 1,55 pixel, projeção em 11,01 s. Retorno visível entre 2,987 e 3,219 s após novo clique nesta amostra, ainda acima da meta. A comparação demonstra redução de etapa, não aceite estatístico ou das demais câmeras. Guia externo, seção 30.19.

Parar durante deslocamento com um destino substituto pendente foi exercitado no hardware: apenas o primeiro comando físico ocorreu, o pendente foi descartado e nenhum centro foi confirmado. Estado terminal observado cerca de 1,42 s após iniciar o clique em Parar; esse intervalo não mede isoladamente a parada mecânica. Durante seis segundos posteriores, ambos os vídeos avançaram e nenhum comando antigo reapareceu. Guia externo, seção 30.20; rapidez do retarget e aceite integral permanecem pendentes.

As leituras de estado óptico e inventário do preset agora se sobrepõem, com despacho condicionado a ambas e limpeza aguardada em falha/cancelamento. 465 testes de captura, navegação e sessão aprovados. Ensaio real confirmou o último alvo com erro de 1,82 pixel, mas levou 13,77 s: metadados venceram durante a primeira operação e provocaram liberação/reaquisição dos recursos. Ganho global não demonstrado; separar renovação dos metadados da continuidade do controle é a próxima correção localizada. Guia externo, seção 30.22.

A candidata seguinte renova metadados vencidos sob a mesma posse de controle e captura, sobrepondo a descoberta à observação obrigatória da parada quando possível. Verifica novamente vínculo e controle; falha descarta metadados parciais e o destino pendente. Autorização, automação atual e continuidade visual continuam obrigatórias na próxima intenção. 474 testes de captura, navegação e sessão aprovados, incluindo vencimento durante movimento/Stop, mudança de vínculo e cancelamento. Ainda requer recarga e validação física; guia externo, seção 30.23.

Validação física posterior exercitou o vencimento e a renovação durante retarget, preservando controle/captura e continuidade da parada. Preparação do segundo destino em 0,584 s, contra 2,301 s no ensaio com liberação; projeção final em 13,445 s e erro de 1,91 pixel. A redução dessa etapa está demonstrada, mas observação do movimento e reconhecimento contextual ainda variam e a meta global permanece pendente. Imagens e decomposição no guia externo, seção 30.24.

Reconhecimento antecipado reutiliza o localizador a partir do primeiro quadro visualmente estável, enquanto Stop e observação continuam. Uma análise por câmera, sem fila ou uso de recursos físicos; resultado antecipado não publica pose/chegada. Encerramento drena a análise e retarget não a aguarda. 773 testes passaram. Ensaio físico: localização final de quadro novo em 0,171 s, projeção confirmada em 9,425 s após retarget e erro central de 0,61 pixel. Ainda falta o retarget físico durante essa análise, a meta de reação e o aceite integral. Guia externo, seções 30.27–30.28.

Retarget físico posterior ocorreu com a análise antecipada ainda em andamento: operação substituída não publicou resultado nem reteve a fila física. Último destino confirmado em 8,934 s, erro central de 0,91 pixel; sequência visual preserva as prévias e não mostra projeção do alvo descartado. Reação observável ainda superior a dois segundos. Vídeo e diagnósticos no guia externo, seção 30.29; Parar/fechar durante essa análise e demais critérios seguem pendentes.

Parar durante reconhecimento antecipado também foi exercitado fisicamente: descartou o destino substituto, consumiu somente o primeiro movimento e terminou sem erro ou chegada atrasada. Controlador encerrado aproximadamente 1,29 s após iniciar Parar; não é medida isolada de frenagem. Nos seis segundos posteriores, ambas as transmissões avançaram e nenhum comando antigo reapareceu. Fechamento durante análise, reação do retarget e aceite integral permanecem pendentes. Guia externo, seção 30.30.

Na continuidade entre destinos, descoberta atual e extensão visual da parada agora se sobrepõem sob o controle retido. Ambas continuam obrigatórias; imagem vencida exige Stop/janela completos, e cancelamento drena a observação antes de liberar captura. 490 testes passaram. Ensaio físico reduziu a preparação do segundo destino para 0,339 s, com erro central de 0,89 pixel; projeção em 9,535 s e reação ainda acima de dois segundos. Melhora da etapa demonstrada, aceite global pendente. Guia externo, seções 30.32–30.33.

Clique fora da tolerância de um ponto nativo exercitou aproximação ampla seguida de refinamento: três movimentos, centro confirmado com erro de 11,39 pixels dentro do limite de 12. Projeção em 14,925 s, acima do teto de 12 s para esse deslocamento médio em condição degradada. A primeira correção teve espera adicional antes do envio ao dispositivo; descoberta do failsafe ONVIF é hipótese a medir, não motivo para remover a proteção. Guia externo, seção 30.34; aceite integral permanece pendente.

Perfil somente leitura mediu 0,76 s para descobrir o timeout ONVIF no cliente novo. Preparação antecipada implementada no contexto da própria posse, após Stop inicial aceito e durante a observação: não ocupa fila física, não adia Stop/preset e não remove a verificação obrigatória no pulso. Cancelamento e liberação drenam a leitura; configuração e posse são revalidadas. 475 testes passaram. Ainda requer recarga e comparação física do primeiro pulso; guia externo, seções 30.35–30.36.

Ensaio posterior confirmou preparação antecipada no hardware: executor do primeiro pulso em 0,053 s, praticamente igual ao transporte, contra 0,769 s com preparação no caminho. Timeout independente preservado. Ganho de etapa demonstrado; total de 19,709 s ainda reprova rapidez, com uma correção adicional e aproximação mais demorada nessa amostra. Erro central de 3,90 pixels. Evidências e gravação no guia externo, seção 30.37; não há aceite integral.

Fechamento durante reconhecimento antecipado foi exercitado pela interface: somente um movimento, encerramento parado e nenhum resultado antigo publicado. Reabertura alinhada em 3,689 s, sessão nova com zero comandos e ambas as transmissões avançando nos seis segundos seguintes. O coletor foi corrigido para reconhecer o contrato de sessão encerrada (HTTP 410); a falha de instrumentação não exigiu repetir movimento. Esse ensaio aprova fechamento/reabertura na candidata, sem certificar recuperação de rede, rapidez do retarget ou aceite integral. Guia externo, seção 30.38.

Observação passiva posterior por 50,8 s: 255 amostras mantiveram Vídeo alinhado e ambos os players avançando, sem pausa, erro ou eventos de carregamento. Capturas inicial, intermediária e final examinadas mostram a projeção presente; zero comandos emitidos. Oscilação não reproduzida nessa janela, sem certificar flashes entre amostras, estabilidade prolongada ou perda de rede. Diagnóstico dos refinamentos mostra respostas diferentes para pulsos iguais e custo dominante posterior ao Stop; proteções e limites preservados. Guia externo, seção 30.39; rapidez continua pendente.

Leitura final da posição agora se sobrepõe à geometria e à confirmação das imagens após estabilidade observada. Ambas são exigidas antes de publicar; leitura lenta renova a imagem e falha/cancelamento drena as tarefas. 726 testes aprovados. Ensaio real confirmou o alvo com erro de 10,60 pixels, quatro comandos e projeção em 18,233 s. Os três ciclos de refinamento somaram 0,677 s a menos que na amostra anterior; comparação não isola toda a variação mecânica e a meta de 12 s continua reprovada. Guia externo, seção 30.40, com gravação e diagnósticos; aceite integral pendente.

Retarget na candidata completa confirmou somente o último destino, com erro de 1,25 pixel, dois comandos e projeção em 9,597 s. Reação visível entre 3,062 e 3,293 s nas duas prévias, ainda acima da meta. Decomposição aproxima 2,20 s até aceitação do novo comando; observação passiva posterior do WebRTC mediu recepção até apresentação de 9–10 ms, sem timestamp de exposição disponível. Não atribuir todo o atraso à renderização nem chamar aceitação de comando de movimento físico. Evidências no guia externo, seção 30.41; aceite integral pendente.

Falha real de recuperação: peer WebRTC fechado sem novo evento deixava a prévia indisponível por mais de 45 s. O player compartilhado agora verifica estados terminais no relógio de estatísticas existente, reutilizando recuperação e backoff. 25 testes e tipos aprovados. Na repetição em navegador real, vídeo novo em 1,646 s e alinhamento em 3,421 s, teleobjetiva contínua e zero comandos PTZ. Cobertura restrita ao fechamento isolado da conexão; não certifica perda prolongada de rede ou câmera. Guia externo, seção 30.42; rapidez do controle e aceite integral continuam pendentes.


Retarget com leitura nativa sincronizada confirmou o último destino com erro de 1,17 pixel e projeção em 9,663 s. A posição nativa mudou antes da prévia; reação visível principal entre 3,527 e 3,650 s continua acima da meta. Telemetria declarada não certifica movimento físico nem substitui imagem. Captura ativa já usa decodificador FFmpeg com uma thread; experimento JPEG sintético não demonstrou ganho ao limitar também o encoder. Nenhuma alteração de transporte sem benefício comprovado. Guia externo, seção 30.43, inclui gravação e limites das medições; rapidez e aceite integral pendentes.


Comparação passiva de imagens reais isolou atraso adicional da prévia: hardware 0,483 s, CPU 0,250 s e hardware restaurado 0,442 s nas medianas das séries. O modo por CPU foi apenas um ensaio reversível por saída, restaurado com readback; ganho de 0,19–0,23 s não certifica reação mecânica nem justifica padrão global. Consumo do publicador e falha/correção do coletor estão no guia externo, seção 30.45. Nenhum comando PTZ adicional.

Persistência de confiança do encoder agora evita regravar e sincronizar registros idênticos a cada quadro. Mantém transições, quarentena, histórico e nova tentativa após falha de escrita; 22 testes de publisher/chaos aprovados. Candidata no checkout, ainda requer recarga para validação na instância. Guia externo, seção 30.46; rapidez e aceite integral continuam pendentes.


Candidata de persistência carregada após recarga autorizada. Reabertura alinhada com sessão nova, zero comandos e ambos os vídeos disponíveis. Em 6,065 s, os dois publicadores avançaram 88 quadros cada e o arquivo de confiança manteve o mesmo mtime: gravações redundantes cessaram no caminho real. Isso não certifica economia integral de recursos nem velocidade do PTZ. Guia externo, seção 30.47. A seção 30.48 registra hipótese de calibração nativa avaliada offline, ainda sem uso para comandos; aceite integral pendente.

Validação histórica ampliou a hipótese nativa para 89 pares em 26 operações, incluindo os dois sentidos. A relação local sustenta investigação de calibração, mas resíduos acumulados e ausência de pares temporalmente vinculados de orientação completa impedem seu uso direto como destino. Nenhum novo comando ou alteração do controlador nesta análise. Guia externo, seção 30.49; velocidade e aceite integral permanecem pendentes.

Diagnóstico limitado existente agora preserva rotação completa, identidade/tempo da imagem e intervalo das consultas de posição, sem novas consultas ou autoridade de controle. 889 testes aprovados. Percurso real curto confirmou centro com erro de 1,52 pixel, mas projeção em 13,94 s ainda reprova rapidez. A coleta expôs posição anterior à imagem renovada e ausência do último registro no manifesto; a gravação final do resultado foi corrigida para incluir os registros atualizados, com 167 testes de sessão aprovados, ainda aguardando recarga dessa última correção. Guia externo, seção 30.50, com gravação e limites de qualificação; aceite integral pendente.

Persistência final carregada e comprovada no retorno real: último quadro localizado presente no resultado. Retorno curto usou um preset, erro de 8,14 pixels contra o clique e projeção em 9,75 s; precisão dentro da tolerância, rapidez ainda reprovada. Modelo de eixo avaliado offline previu ponto intermediário separado do ajuste com 0,36 pixel e três pontos atuais usando referências históricas com 1,16–1,60 pixel. Isso não qualifica comando absoluto, dinâmica ou histerese; nenhum parâmetro experimental instalado no controlador. Guia externo, seção 30.51; aceite integral pendente.

Expiração durante a medição final agora reutiliza a renovação de continuidade já existente, mantendo retorno à estabilidade integral quando necessário e rejeição da imagem antiga. 348 testes aprovados; candidata carregada. Clique médio real terminou com erro de 6,84 pixels e projeção em 14,88 s, ainda acima da meta. O ensaio não teve expiração, portanto não comprova economia temporal da correção. Modelo geométrico previamente ajustado previu o novo endpoint de pulso reverso com 1,26 pixel, mas continua sem autoridade de atuação. Guia externo, seção 30.52; aceite integral pendente.

Instrumentação real separou a espera da projeção: controlador em 6,27 s, imagem alinhada em 8,71 s, com 0,77 pixel de erro. Primeira localização do navegador levou 2,01 s e expirou; nova imagem localizou em 95 ms. Candidato offline ajustou correspondências originais do backend ao raster do navegador em 66 ms, contra 1,41 s do caminho normal, com orientação próxima e três negativos sintéticos rejeitados. Ainda não implementado ou qualificado para origem, época e ambiguidade; não é ganho de produto certificado. Guia externo, seção 30.53; rapidez e aceite integral pendentes.

Rodada diurna de fechamento do MVP: chegada com um comando, erro de 1,88 pixel e projeção em 8,60 s; troca de destino durante movimento confirmou somente a última intenção, erro de 1,84 pixel e projeção em 8,29 s após o segundo clique. Prévia durante movimento e projeção final examinadas em capturas e gravação. Redimensionar, minimizar, arrastar e usar zoom/scroll da visualização não emitiram comandos PTZ. Reconexão alinhada em 2,69 s; retorno de aba realmente oculta em 3,46 s, após retirar interferência da emulação de foco do instrumento. 36 testes de interface aprovados. Guia externo, seções 30.56–30.57, registra orçamento renovado e prioridade ao MVP. Caminhos funcionais comprovados não encerram as metas de velocidade, qualificação entre câmeras ou consumo global.

Observação do navegador agora pode reaproveitar pares originais de referência de outra captura qualificada, refazendo a geometria sobre os pixels atuais. Mantém identidade, validação independente, ambiguidade, frescor e recuperação; não copia pose nem cria cadeia de imagens. 238 testes aprovados e candidata carregada. Chegada real: projeção em 7,07 s, apenas 0,36 s após o controlador, erro de 3,12 pixels. Retarget: projeção em 6,82 s após o segundo clique, intervalo de 0,21 s após o controlador, erro de 2,68 pixels. Observação posterior de 45 s manteve alinhamento e ambos os vídeos avançando, sem eventos de carregamento nas 225 amostras. Guia externo, seção 30.58, com gravação e limites: reação mecânica, distribuição das metas temporais e performance integral continuam pendentes.

Análise da gravação localizou a reação visível ao retarget entre 2,93 e 3,11 s, ainda acima de 2 s; inclui transporte e amostragem. Os registros confirmam controle retido, parada observada e preparação do novo comando, sem comprovar espera removível com segurança. Garagem também abriu com vídeo alinhado pelo mesmo seletor, apenas uma fonte e sem teleobjetiva artificial; nenhum movimento realizado nessa câmera. Frente restaurada alinhada e parada, sem comandos na troca. Guia externo, seção 30.59; não equivale a qualificação mecânica da Garagem ou aceite completo.

Atividade em segundo plano medida sem emulação de foco: requisições próprias caíram de 34 para zero na janela de aproximadamente 15 s; ambos os vídeos pararam de avançar, CPU do Chrome dedicado caiu de 22% para 0,5% de um núcleo e retorno alinhado ocorreu em 2,44 s. Player normal exercitado com a fonte principal e preferências restauradas. Seu consumo de 7,2% no Chrome usava um vídeo de 1920 pixels, enquanto a panorâmica usava dois de 1280 pixels; a diferença não isola o custo da projeção. Backend manteve consumo de base próximo de três núcleos nos cenários oculto/normal, com outros trabalhos ativos. Guia externo, seção 30.60, preserva medições, limites de memória e pendências; nenhum pipeline foi alterado para melhorar os números.

Três intenções reais A→B→C: B e C chegaram com 4 ms de intervalo; somente A e C geraram operações físicas. C foi confirmado com erro de 2,37 pixels, dois comandos totais. Fundo temporário limpo e recomposto sem interromper alinhamento; 60 arquivos oficiais permaneceram idênticos por SHA256. Movimento manual externo à sessão retirou a projeção antiga em 1,13 s e realinhou em 2,15 s, sem retorno automático ao alvo anterior. Esse ensaio usa o controlador Toposync e não prova atuação via aplicativo do fabricante. Mais 16 testes geométricos aprovados. Guia externo, seção 30.61, e auditoria de MVP preservam as pendências de aceite integral.

Clique fora do campo atual, em região coberta da panorâmica, foi confirmado em ensaio real: percurso reconstruído de 51,76°, dez comandos, projeção em 34,29 s e erro de 8,14 pixels na análise de 960 pixels. A geometria inicial comprovou que o alvo estava fora do vídeo. Os ciclos de movimento/parada somaram 25,53 s; localização, 6,05 s. O caminho funcional está demonstrado, mas a rapidez de percurso longo continua reprovada; resultados próximos a referências nativas não representam toda a panorâmica. Guia externo, seção 30.62, registra gravação, diagnóstico e limite da conclusão. Nenhum limiar de segurança alterado.

Preparação nativa existente validou uma referência no novo ponto com saída e retorno reais, sem alterar controlador ou tolerâncias. O mesmo clique longo passou de 34,29 s e dez comandos para 7,76 s e um comando, com erro de 7,33 pixels. Três chegadas entre pontos preparados tiveram mediana de 7,22 s e máximo de 7,76 s; o resultado não cobre primeira visita ou regiões arbitrárias. Reação inicial visível permaneceu entre 2,91 e 3,27 s, ainda acima da meta. Guia externo, seção 30.63, registra gravação e qualificação: preparar referências na aquisição é útil, mas não encerra o aceite de rapidez ou retarget.

Novo clique durante movimento deve substituir o destino anterior, mantendo apenas uma intenção pendente e uma operação física. O fluxo serial existente e o teste real A→B→C cumprem essa regra; a reação ainda precisa atingir a meta temporal. Ensaio atual do botão Parar, acionado após movimento detectado por imagem, terminou sem alvo pendente ou resultado antigo em 1,56 s; projeção voltou em 3,57 s. O tempo do controlador não isola o instante físico da parada. Guia externo, seção 30.64, reafirma o requisito do usuário e preserva essa distinção.

Consulta de estado atrasada que falha após novo clique agora verifica sessão e sequência antes de limpar a apresentação ou mostrar erro. Regressão reproduziu a falha anterior; nove testes de polling/ordenação/época e typecheck passaram. Falhas atuais continuam visíveis e o watchdog foi preservado. Reabertura real voltou alinhada e parada, sem comandos físicos. Guia externo, seção 30.65; mudança protege a UX da última intenção, sem alegar ganho mecânico.

Clique já centralizado deixa de selecionar retorno nativo redundante quando a dica visual recente indica tolerância atendida. A dica só escolhe o caminho: chegada continua dependendo de imagem nova, parada e medição independente. 345 testes passaram. Após recarga, repetir o mesmo clique confirmou centro em 2,36 s, erro de 3,32 pixels e zero deslocamentos; nenhuma detecção de movimento nas 18 amostras. O caso não entra na distribuição de rapidez mecânica. Guia externo, seção 30.66.

Cancelamento pode reutilizar um recibo de Stop recente e ainda vigente sob a mesma posse, evitando envio duplicado; a janela visual de parada continua obrigatória. Default dos demais fluxos preservado e falha de qualificação conserva novo Stop. 745 testes passaram. Retarget real confirmou só o último alvo com erro de 3,32 pixels; reação visível entre 2,88 e 2,98 s continua acima de 2 s, sem ganho perceptível comprovado. Guia externo, seção 30.67, contém gravação e limites da comparação.

Falhas conhecidas de apontamento receberam mensagens compreensíveis na interface: expiração, perda de controle, rota/chegada não qualificadas e referência salva alterada, entre outras. Nenhum gate ou comportamento físico modificado. Typecheck aprovado; sessão real permanece alinhada e parada, sem novo comando. Guia externo, seção 30.69; testes de falhas físicas não são inferidos da tradução dos códigos.

Janela ampliada de recursos: aproximadamente 92 s visíveis com 91/91 amostras alinhadas e ambos os vídeos avançando; aproximadamente 92 s ocultos com zero consultas próprias e vídeos suspensos. Chrome dedicado caiu de 22,5% para 0,5% de um núcleo; retorno alinhado em 3,04 s, sem comandos PTZ. Backend teve outros processos mudando durante a coleta, portanto sua variação não foi atribuída integralmente à panorâmica. Guia externo, seção 30.71, mantém série de memória e limites da medição.
Resposta atrasada da mesma intenção não deve desfazer uma chegada já confirmada nem voltar a mostrar movimento. A proteção foi acrescentada à aceitação de estados da interface, mantendo novas intenções e bloqueios prioritários; 11 testes determinísticos de ordenação, consulta e épocas passaram. A extensão de câmeras exige compilação própria (`npm run build:extension-ui -- cameras`); recarregar apenas o frontend principal não comprova que seu código atualizado foi servido. Pacote recompilado e navegador reaberto, mas a repetição do ensaio de resposta atrasada com esse pacote permanece pendente. Não atribuir à correção evidências produzidas com o pacote anterior.

Em 27/09/2026, após autorização para interação mecânica, o ensaio pontual da Frente Reolink enviou somente um Stop pela API. Recibo aceito em 0,126 s, estado físico IDLE e imagens diretas antes/depois disponíveis; não houve deslocamento comandado. Posição permaneceu desconhecida e `geometry_safe=false`: retorno, precisão e parada a partir de movimento não foram certificados. A revisão `0bb97cd4`, em processo isolado com uma fonte direta a 1 quadro por segundo, entregou snapshot com frescor do decodificador em 2,80 s; evidência de captura física continuou não verificada. O serviço preexistente retornou 503 e sua revisão carregada não foi qualificada. Diagnóstico e recibos privados permanecem no guia externo da Goal e em seus artefatos; esse ensaio não substitui os aceites de cobertura ou movimento.

A recuperação do backend restaurou a disponibilidade, mas a inspeção visual reprovou a ingestão centralizada da Frente: a repacotização produziu corrupção, também reproduzida no candidato MediaMTX v1.21.1. Somente `wide_main` passou ao modo direto já suportado e entregou imagem íntegra. A referência panorâmica anterior ficou incompatível com a identidade da fonte; nenhum contrato de identidade foi relaxado. A verificação nativa de controle terminou antes da aquisição de posse com `external_automation_active`, sem ensaio de movimento ou retorno. A API agora reutiliza o diagnóstico conhecido, em vez da mensagem genérica; a interface já traduzia esse código. Permanecem pendentes exclusividade física, referência compatível e os aceites de movimento e cobertura.

Em novo ensaio autorizado de 27/09/2026, a Frente confirmou rastreamento nativo ativo e retorno automático desligado. O rastreamento foi suspenso temporariamente por controle Reolink documentado na implementação de referência; leitura completa confirmou que somente esse campo mudou. A verificação de produção terminou em 32,07 segundos: pan positivo e retorno visual aprovados, pan negativo sem resposta visual suficiente, demais verificações não alcançadas. O controlador confirmou enquadramento restaurado; Stop adicional foi aceito e a configuração nativa original foi restaurada por igualdade completa. O resultado integral permanece reprovado.

A análise offline dos replays preservados confirmou deslocamento de 10,31 pixels no primeiro movimento e 0,029 pixel nos 137 quadros da tentativa rejeitada, na análise de 960 pixels. O transporte dessa tentativa consumiu 133 milissegundos frente ao pulso solicitado de 120, deixando zero tempo remanescente. Isso sugere investigar duração efetiva e resposta mecânica; não comprova causa única nem justifica reduzir tolerâncias. Nenhuma nova captura panorâmica, alteração de limiar ou qualificação integral de cobertura foi realizada.

A verificação passa a usar pulsos de 300 milissegundos, duração já usada na busca de referência do scanner, em vez do piso de microcorreção de 120 milissegundos. O transporte continua descontado do orçamento, sem reiniciar a duração após a resposta. Permanecem doze verificações, reserva de retorno antes de mover, retorno visual após cada movimento e interrupção na primeira falha. Dezoito testes focados passaram, incluindo retorno indisponível, retomada sem repetição de comandos e resposta lenta. Esse resultado é de software; o ensaio físico anterior de 120 milissegundos permanece reprovado e não qualifica a nova duração.

O ensaio real de 300 milissegundos, com a revisão `c1e0cd76`, terminou em 52,12 segundos. As quatro direções passaram uma vez com retorno confirmado; na segunda repetição de pan positivo o retorno falhou. O destino salvo deixou erro de 4,02 pixels e a única correção visual aumentou o erro para 7,75 pixels, provocando interrupção por `visual_error_increased`. Resultado integral reprovado: quatro de doze verificações aprovadas, estado físico parado, enquadramento inicial não confirmado. Stop foi aceito e os parâmetros nativos foram restaurados por igualdade completa; isso não equivale a restaurar a posição. Nenhum limiar foi reduzido ou novo retorno disparado para encobrir a falha. A próxima investigação deve usar o replay da correção e sua direção/resposta antes de autorizar outra tentativa pelo controlador.

A análise offline do retorno reprovado encontrou divergência entre a previsão da sondagem inversa (50 milissegundos) e o comando enviado para direção ainda não medida (80 milissegundos). A seleção agora prevê os mesmos 80 milissegundos, considera o lado em que o retorno nativo deixou a imagem e recusa a sondagem genérica quando a evidência de saída não prevê melhora em nenhuma direção. A evidência continua sendo uma hipótese de direção, não calibração de ganho. Nos dados capturados do retorno reprovado, a decisão corrigida não despacha a microcorreção que piorou o erro. Os 180 testes do módulo de navegação passaram; duas regressões cobrem ultrapassagem e ausência de fallback cego. Não houve novo movimento físico. Retorno preciso permanece não qualificado: a proposta de velocidade menor calculada pelo planejador existente exige comprovação da resposta real antes de uso ou aceite.

Uma leitura ONVIF do perfil exato da Frente declarou espaço contínuo normalizado de −1 a 1, sem precisão física ou posição absoluta verificável. Ensaio pontual pela API existente reservou e conferiu um preset próprio, suspendeu o rastreamento nativo e enviou uma única sondagem de 80 milissegundos a velocidade 0,05. O transporte consumiu 68 milissegundos; restaram 12 milissegundos do orçamento. Imagens íntegras antes/depois mostraram apenas 0,31 pixel de diferença, insuficiente para qualificar uma resposta fina útil. Após uma tentativa de retorno e Stop, a imagem ficou a 0,28 pixel da referência desta rodada; isso não certifica repetibilidade nem restaura retrospectivamente a referência do ensaio anterior. Parâmetros nativos restaurados por igualdade completa. O preset temporário foi removido com leitura posterior e preservação exata dos demais. A resolução fina continua não qualificada; nenhuma resposta linear de velocidade/tempo foi promovida a calibração.

Na retomada de 27/09/2026, o diagnóstico offline confirmou que tanto o deslocamento mediano quanto o percentil 95 pioraram na correção rejeitada. Dois pares estáticos preservados apresentaram cerca de 0,014 e 0,013 pixel; a diferença entre métricas não explica aquela falha. Dez testes focados de orçamento, velocidade não qualificada e recusa de ultrapassagem passaram. O novo ensaio mudou a variável para uma sondagem de 200 milissegundos a velocidade 0,025, com retorno reservado. Uma falha de consulta nativa encerrou a primeira preparação sem movimento ou alteração; nova leitura instrumentada confirmou Login/GetAiCfg/Logout antes de uma única retomada. O pulso deslocou 22,01 pixels, portanto não qualificou controle fino. Retorno e estabilidade visual foram confirmados nesta rodada, com erro de 0,078 pixel; não é prova de repetibilidade. Stop aceito, configuração nativa restaurada e somente o preset temporário removido, preservando os demais. A API manual usada não mudou entre o backend carregado em `c1e0cd76` e o checkout `0d0a9294`; não houve reinício nem uso do planejador novo durante a sondagem. Duração do motor e ganho entre velocidades continuam desconhecidos; reduzir velocidade nominal não demonstrou reduzir o passo ao necessário para corrigir o resíduo anterior. Nenhuma tolerância foi relaxada.

A segunda sondagem manteve 200 milissegundos e reduziu somente a velocidade para 0,005. O deslocamento foi maior, 67,80 pixels; transporte de 72,8 milissegundos e saldo de 127,2 milissegundos não explicam a duração física do motor. Uma única tentativa de retorno reservado terminou a 6,75 pixels da referência, reprovando o limite de 3 pixels. Pares estáticos antes, depois e após retorno ficaram abaixo de 0,02 pixel; imagens foram inspecionadas e estavam íntegras. Stop aceito e configuração nativa restaurada por igualdade completa, mas posição de retorno não confirmada. O preset próprio foi preservado para diagnóstico, sem nova chamada ou correção cega. O orçamento acumulado registra dois deslocamentos e dois retornos; a falha de retorno encerra a rodada mesmo com saldo disponível. Esses dados refutam usar uma redução nominal de velocidade como calibração linear; não identificam isoladamente causa mecânica, temporização ou interpretação pelo firmware. Retomar movimento exige resolver a condição de retorno e estabelecer hipótese verificável nova, mantendo bloqueados cobertura e seguimento que dependem desse controle.

## Integração da interface — 02/10/2026

Após a imagem salva, a interface conduz à seção de mapeamento da mesma câmera e à consulta de disponibilidade da panorâmica ao vivo. Câmeras impedidas mostram o motivo de incompatibilidade no seletor. A remoção da imagem ativa invalida a continuação; uma imagem disponível continua sem certificar cobertura ou retorno físico. O texto inicial deixou de prometer uma captura limitada a duas faixas.

Verificação focal: transições, ordenação de estado, epoch e traduções aprovados; aplicação renderizada com replay explícito de imagem salva, candidata reprovada e geometria incompatível, sem comandos físicos. Retorno preciso e cobertura conservam os resultados e impedimentos anteriores. Registros internos desta rodada ficam no diretório externo `~/.codex/task-artifacts/toposync/integrated-goal-20260926/ux-integration/`.

## Remoção do editor legado — 04/10/2026

O elemento de câmera mantém duas entradas: calibração pela panorâmica salva e mapeamento do chão com geometria métrica. O editor antigo de calibração, seu diálogo de poses e auxiliares privados sem consumidores foram removidos; os componentes ativos e seus controles de evidência permanecem iguais. Esta simplificação não altera os critérios de cobertura, precisão ou retorno físico.

No mapeamento do chão, imagem e planta passam a ocupar uma coluna em telas estreitas. Os marcadores acompanham o redimensionamento da imagem, inclusive suas faixas vazias, e os campos permanecem dentro dos cartões. Fonte, parâmetros medidos da lente e validação continuam acessíveis; a adaptação de layout não modifica pontos salvos nem aprova geometria.


## 08/10/2026 — preparação opcional e nova validação física

A captura agora tenta preparar uma referência de aproximação rápida somente depois de publicar uma panorâmica qualificada e confirmar o retorno. A tarefa de captura é a proprietária dessa preparação; leitura de estado e reabertura da página não iniciam movimento. Falha da referência não invalida a imagem, e uma referência de candidata continua vinculada àquela imagem e revisão. Interrupções não reiniciam essa preparação automaticamente.

A interface diferencia incompatibilidade da panorâmica, conflito de revisão, permissão e conexão. A preparação manual fica em uma seção recolhível. Botões indisponíveis têm cursor e aparência próprios, sem animação de interação; transformações de posicionamento dos marcadores são preservadas.

Ensaios físicos realizados na instância reiniciada, sem alterar a configuração:

- Frente (`b1faec4d073a40159e71bb5a9ff21844`): preparação bloqueada por rastreamento automático ativo, confirmado por leitura do equipamento. Nenhuma captura qualificada.
- Garagem (`13ab2adb2609419a8581154c741e30e9`): movimento observado; parada confirmada. Retorno não aprovado: erro final de 17,08 pixels na análise de largura 960, acima do limite de 3 pixels. O pulso corretivo de 80 milissegundos cruzou a referência e aumentou o erro; não houve repetição cega nem relaxamento de limites.
- Os catálogos de posições preexistentes foram comparados antes/depois e preservados nas duas câmeras.

A integração de software não certifica aproximação rápida física, nova panorâmica nem mapeamento real na composição. Permanecem pendentes: liberar o controle exclusivo da Frente, resolver e qualificar o retorno da Garagem, gerar panorâmicas compatíveis, comparar tempos de aproximação e concluir seis pares de ajuste mais dois de conferência reais.


## 09/10/2026 — proteção comum e evidência do retorno

A aquisição do adaptador agora atualiza observações e exige a mesma qualificação de automações usada pela navegação e pela preparação de referência. Estado desconhecido sem confirmação explícita impede nova aquisição; automação ativa prevalece sobre confirmação salva. A limpeza de referências continua verificando propriedade/vínculo e não precisa adquirir controle de movimento. Stop permanece independente desse bloqueio.

Recibos registram início/fim monotônicos da execução; Stop automático tem motivo, vínculo e resultado próprios, associados ao diagnóstico do scanner. Esses tempos não são timestamps físicos do motor. Uma reserva limitada a um replay adicional por trabalho preserva a correção reprovada depois da estabilização, mesmo com os replays ordinários já preenchidos; o identificador não substitui o replay original da observação.

Validação: 1.258 testes da bateria de captura/controle/navegação/scanner/referências/fonte aprovados; verificações focais posteriores cobriram exposição do recibo do watchdog, limpeza sem aquisição, mensagem de automação desconhecida e identificação do replay reservado. Typecheck, compilação da extensão e diff-check aprovados. A compilação mantém o aviso existente de tamanho dos pacotes.

Leitura nativa atual da Frente ainda reportou rastreamento ativo. Nenhum movimento novo foi executado nesta rodada. A qualificação física do controle, a nova panorâmica e a calibração real permanecem pendentes de condições operacionais verificadas; esta etapa não certifica hardware nem altera os limites de precisão.

### Continuação após confirmação operacional — 09/10/2026

Após o usuário ajustar a Frente, a leitura nativa confirmou rastreamento e retorno automático desligados. A confirmação humana atual da Garagem foi registrada pela API, sem outras alterações de configuração nessa operação.

O ensaio pode agora limitar explicitamente a quantidade de verificações; uma rodada limitada não certifica o controle completo. As primeiras rodadas de um deslocamento/retorno passaram nas duas câmeras. Na sequência completa, a Frente passou em 12/12 verificações, com erro máximo de 2,637 pixels. A Garagem passou em duas e encerrou na terceira: retorno vertical com erro final de 6,420 pixels e resposta insuficiente ao pulso corretivo de 80 ms. Parada confirmada, retorno não confirmado; replay da correção preservado. Nenhuma captura nova da Garagem foi iniciada.

A Frente produziu 21 imagens na captura `6604e5bea7b24ee39d52d60f1a5e45e0`, confirmou retorno e preparou automaticamente a referência rápida `11f4a33794a3554b86e1ceafb52c575e`. A imagem `a1e8cb95659c46198e1a76d10e1d5c13` foi inspecionada e adotada pela interface; a anterior foi preservada. Cobertura permanece parcial, sem certificação do alcance total. A referência permaneceu pronta após reinício; aceleração em trajetórias comparáveis ainda não foi medida.

O wizard passou a enquadrar a área fotografada a partir da máscara também em rascunhos importados. A revisão dos pares ficou abaixo das imagens e a altura desktop foi ajustada para evitar que o rodapé cortasse a região de marcação. Conferência visual real em desktop e largura 390: sem transbordamento horizontal, alvos de pelo menos 44 pixels e estado desabilitado perceptível. Regressões focais: 8 testes do scanner, 5 da API de verificação e 45 da API de mapeamento aprovados; typecheck e build aprovados.

A alternativa de retorno por posição nativa da Garagem não chegou a movimentar: oito posições ocupam os oito espaços anunciados, e a criação não foi confirmada. O catálogo anterior foi preservado. Liberação de uma posição preexistente aguarda autorização específica. O rascunho da Frente permanece sem pares até esclarecer a correspondência da casa com a planta; calibração real e entrega integrada continuam pendentes.

### Prévia utilizável da Garagem — 09/10/2026

Após o pedido explícito de visualizar uma panorâmica mesmo com retorno impreciso, uma aquisição limitada partiu do enquadramento atual estabilizado, usando a política existente e sem alterar tolerâncias. A captura `49446549149a4bc399b6f619f6cb63f2` preservou 19 fotografias, incluindo expansão inferior e ambos os lados. Duas ligações locais recusadas limitaram a cobertura; não foram aprovadas por exceção.

A reconstrução `1146e50460ff44d093ddee52fa7faadc` passou na avaliação geométrica (percentil 95 do erro reservado: 1,349 pixels na largura 960). A imagem foi inspecionada, adotada pela interface e aberta no wizard da Garagem, compatível com a fonte atual. Mostra portão, carro e piso; tem cobertura parcial e marcas de horário repetidas na borda superior. A imagem anterior permanece salva, os oito presets não mudaram e as composições permanecem iguais ao registro inicial desta tarefa.

O retorno terminou com parada confirmada e erro visual de 6,273 pixels, acima dos 3 pixels exigidos. Quatro correções reduziram o erro de 45,272 pixels até esse resultado, esgotando o orçamento existente. A resposta variável aos pulsos curtos permanece uma limitação observada, sem diagnóstico mecânico conclusivo. A aproximação rápida foi corretamente omitida por retorno não confirmado. A prévia pode ser marcada no wizard, mas não certifica retorno preciso, cobertura completa ou calibração real dos pares na composição.

### Simplificação dos avisos e entrada no mapeamento — 09/10/2026

Uma imagem compatível e qualificada com limitações passa a apresentar um aviso discreto, com explicações recolhidas sobre cobertura, retorno e aproximação rápida. Parada não confirmada, imagem incompatível e qualidade reprovada continuam visíveis. Candidatas sem avaliação de qualidade são explicitamente apresentadas para revisão, inclusive no recorte.

O wizard inicia pelo entorno da câmera, ajustando a escala à dimensão do painel. A extensão inicial da vista usa o componente genérico existente e não altera coordenadas, geometria ou pontos. A troca entre pares preserva a navegação; uma marcação ainda vazia não provoca mais mensagem de recuperação de conteúdo.

Validação de software: oito cenários de navegador aprovados em ambiente isolado, cobrindo seis pares de ajuste e duas conferências, ativação, reabertura, correção/desfazer, recortes 2D/3D, tela estreita em português e distinção entre limitações da imagem e parada incerta. Typecheck do frontend e da extensão, build da extensão e diff-check aprovados; permanece o aviso de tamanho dos pacotes. O simulador de fonte foi atualizado ao contrato existente de limpeza de referências gerenciadas.

Conferência visual com a panorâmica real da Garagem em larguras de 320, 768, 1024 e 1440 pixels, sem transbordamento horizontal. Nenhum novo movimento ou captura física nesta etapa. Composições preservadas. A validação sintética não substitui a identificação e conferência dos pares físicos da Garagem, ainda pendentes.

### Diagnóstico e revisão do mapeamento — 10/10/2026

O estimador passa a refinar candidatos antes de rejeitar o consenso angular. Os limites de seis ajustes consistentes, 80% de consenso e 1° continuam iguais, e as conferências não participam do ajuste. Candidatos recusados conservam diferenças por ponto para diagnóstico, sem publicar projeção utilizável.

O assistente mantém navegação de etapas e pontos visível acima das imagens, remoção próxima do ponto selecionado, conferências A/B, estados distintos para salvo e validado, diferenças angulares e acesso à revisão mesmo com ativação bloqueada. A ação desabilitada tem estilo e explicação visíveis. Rotação da composição, vistas, ampliação, deslocamento, expansão, teclado, toque, recuperação e substituição do ativo foram preservados.

Validação de software: 38 testes de geometria e 45 da API aprovados; 31 cenários de navegador aprovados, sem repetição automática nem testes intermitentes na rodada aceita. Verificações de tipos do frontend e da extensão, recortes espaciais, compilação da extensão e documentação em inglês e português aprovadas. Permanece o aviso existente de tamanho dos pacotes. Testes de navegador usam fonte simulada; não qualificam hardware.

Na instância real, os mesmos oito pontos do rascunho da Frente foram reavaliados, revisão 20 para 21, sem mudar suas coordenadas ou a composição. Os seis ajustes concordam dentro de 1°, mas as conferências A e B divergem 4,54° e 1,91°. O bloqueio agora informa essas pendências e oferece acesso direto aos pares. A divergência não estabelece se a causa está na marcação, nas medidas, no plano do piso ou na reconstrução da panorâmica. Nenhuma nova captura, movimento físico ou ativação foi realizada. A jornada real completa e a precisão física continuam pendentes.

### Pontos fantasmas como exploração principal — 10/10/2026

O assistente agora abre a exploração bidirecional após os seis ajustes e conserva previsões utilizáveis mesmo quando as conferências reprovam. A prévia de inspeção é identificada como provisória e tem elegibilidade própria; os critérios de ativação e a projeção em uso não foram relaxados. Geometria inválida, fonte incompatível, máscara ausente e revisão desatualizada continuam bloqueando a previsão. Marcar conferências independentes oculta as sugestões; a exploração pode ser retomada pela segunda etapa.

As imagens ganharam espaço, o diagnóstico fica abaixo delas e o estado da prévia aparece junto da instrução. Hover, setas e toque em exploração consultam o cálculo sem criar pares; arrastar continua navegando. Rotação da composição, ampliação, deslocamento, expansão e contexto entre etapas foram preservados.

Validação: 84 testes de geometria/API e 33 cenários de navegador aprovados, incluindo exploração com conferências reprovadas, rejeição da mesma solução pelo projetor de uso normal, quatro rotações, teclado, toque, máscaras, revisões, ativação simulada, recuperação, idiomas, ingress e recortes 2D/3D. Verificações de tipos, recortes e compilação da extensão aprovados; documentação compilada nos dois idiomas. Permanece o aviso de tamanho dos pacotes.

Na Frente real, a previsão foi observada nos dois sentidos com o rascunho da revisão 21 ainda reprovado. O cursor sobre A na panorâmica produziu uma posição na composição; a consulta na composição produziu o marcador na imagem. Os hashes da configuração e do rascunho permanecem iguais aos anteriores à recarga. Nenhuma nova captura, movimento físico ou ativação foi executada. Essa inspeção comprova disponibilidade da interação, não precisão física do mapeamento.

## Primeira etapa dos itens 11 e 12 — 10/10/2026

Configurações passam a resumir referência visual, mapeamento e posicionamento por fonte/composição, com revisão validada pelo serviço ativo. Contagens antigas não certificam panorama; fontes ópticas distintas e seleção de elemento são preservadas. A identidade óptica continua disponível em informação avançada.

Nova publicação guarda resposta causal local vinculada à geometria final. Reconstrução não prepara mais presets nem inicia movimento adicional. A interface dispensa preparação de pontos; navegação ao vivo não consome os antigos. Limpeza explícita e parada de recursos gerenciados permanecem disponíveis. Zoom óptico fixo, localização atual, orçamento e conferência independente de chegada são preservados.

Existe suporte separado para referência métrica e resolução canônica de alvos sem movimento. Atenção não retorna silenciosamente a presets antigos diante de panorama ativo. A migração completa de execução da atenção permanece pendente do contrato físico qualificado.

Estado de aceite: implementação parcial dos itens 11/12. Modelos candidatos de resposta não estão habilitados nas câmeras reais. Avaliação numérica dos registros históricos não demonstrou domínio preditivo qualificado; não houve nova captura, movimento, benchmark de hardware ou certificação de ganho nesta implementação. Cobertura visual e reconstrução pronta continuam distintas de cobertura física aceita. Registros internos e resultados detalhados permanecem fora do repositório.

A criação privada de pontos nativos também foi retirada; a manutenção explícita conserva os registros existentes. No vídeo espacial 2D/3D, uma referência panorâmica selecionada impede a restauração de geometria antiga, mesmo quando inválida. As demais câmeras conservam suas camadas independentes. Verificador espacial, tipos e regressões de manutenção/API/navegação aprovados.


## Estado atual — migração de atenção e consumidores, 10/10/2026

A migração de software dos itens 11/12 está concluída para a jornada panorâmica.
Perfis novos selecionam fonte, elemento/composição, região explícita e retorno
mapeado. O operador usa o perfil; API, arbitragem, acompanhamento em simulação,
prioridades, tempos, pausa, cancelamento e recuperação usam o alvo panorâmico.
Perfis antigos permanecem para revisão explícita, sem inferência de destinos,
reescrita em leitura ou comandos durante a migração. O painel está registrado em
Configurações. Fontes ópticas e dados métricos preservam seus próprios contratos.

O despacho visual reutiliza a concessão de atenção, sem segunda aquisição nem
criação de presets. Aceite exige destino/comando/concessão/isolamento exatos,
chegada visual recente de até 12 pixels, retorno de até 3 pixels, parada e época
de movimento correspondentes. Mudança de revisão, captura vencida ou tomada de
controle interrompem a operação. Zoom permanece fixo. O caminho de navegação
não aceita parâmetros de atalhos por pontos nativos; manutenção explícita dos
recursos antigos continua restrita à propriedade comprovada.

O vídeo espacial e as áreas oferecidas pelo editor respeitam a referência
panorâmica selecionada, sem recuperar camadas antigas quando inválida. A ação
explícita de preservação métrica copia registros completos de lente/pose/solo
para `metric_calibrations`, sem alterar os originais ou substituir referências
já escolhidas. Referência vazia explícita é autoritativa. Nenhuma altura ou pose
tridimensional é inferida da panorâmica.

Validação: bateria integrada de 1.143 testes aprovada; após reforçar captura
recente e intervenção durante navegação pendente, 116 testes de atenção
aprovados. Três cenários de navegador cobrem criação em simulação em 1440/390
pixels, bloqueio de modo físico e migração explícita de perfil antigo. Tipos,
verificadores espaciais, traduções e compilação das extensões foram conferidos.
Documentação do produto acompanha o contrato nos dois idiomas; resultados
reproduzíveis e evidências estão no diretório externo da tarefa.

Qualificação física separada e pendente. Não houve nova captura, movimento,
alteração de configuração real, promoção de modelos, benchmark ou certificação
de ganho nesta continuação. Uso físico exige qualificação de chegada e retorno
vinculada à identidade da fonte, composição, artefato, geometria e revisão exatos.
O aceite de software não encerra C4 nem comprova cobertura física ou precisão do
equipamento. Nenhum commit, push ou deploy nesta etapa.

## Disponibilidade espacial de eventos

O caminho de mapeamento, tracking, agrupamento e notificações preserva motivos de indisponibilidade por objeto e distingue grupos parcialmente localizados. Uma posição anterior não substitui uma observação atual sem mapeamento. Encerramentos conservam a última evidência do sujeito; recuperação informa trajetória parcial e não liga pontos através da lacuna registrada. O diagnóstico do nó e a notificação exibem degradação espacial. Esse contrato de software não certifica precisão física nem reconstrói o histórico automaticamente.

## Interface de mapas e projeções — 13/10/2026

O mapeamento oferece alternância entre panorâmica e composição em telas estreitas, mantendo as duas vistas montadas e seus estados de navegação. No seletor, referências configuradas são pré-condições; fontes e cobertura continuam verificadas ao abrir a projeção. Falhas panorâmicas identificam a fonte afetada e dão acesso ao seu mapeamento, preservando as camadas disponíveis. Carregamento e impossibilidade de consultar o estado não são tratados como reprovação geométrica.

Validação de interface: alternância móvel e abertura contextual observadas no navegador, com regressões de foco, traduções e ciclo de vida aprovadas. A inspeção da composição real exibiu uma panorâmica salva e identificou geometria indisponível de outra fonte sem bloquear a cena. Não foram executados movimentos, nova captura ou ativação de calibração. Essa entrega não certifica precisão física, cobertura ou qualificação métrica.

### Região visual no pipeline e prévia de áreas — 14/10/2026

Implementado o operador `camera.panorama_region`, com desenho sobre referência
salva esférica ou de imagem única, critérios espaciais, correspondência visual e
saída de observações para `camera.region_occurrence`. O filtro por área continua
selecionando áreas da composição por identificador e oferece prévia observacional.
O editor reaproveita a superfície de máscara de movimento; não há outro editor
de pipelines. Referência substituída não move silenciosamente o desenho salvo.

Enquadramento opcional usa o controlador de atenção existente, condicionado a
perfil qualificado para a mesma referência e confirmação sobre tracking nativo.
Execução remota permanece bloqueada sem qualificação dos artefatos no executor.
Validação automatizada e de navegador usa imagens sintéticas e serviços simulados.
Não houve movimento físico nem habilitação de pipelines reais nesta entrega;
precisão física, iluminação noturna e retorno mecânico continuam pendentes de
aceite por câmera. Esta implementação não certifica cobertura ou segurança física.


### Prontidão da resposta para seguimento

A preparação local e seu estado passivo exigem resposta bidirecional no eixo, usando o mesmo verificador do navegador. Capacidade temporal e resposta em apenas um sentido não certificam prontidão para seguir. Cache sem essa evidência exige nova preparação dentro do orçamento vigente; não renova idade, concessão ou capacidade. Os testes de software não certificam seguimento físico.


### Orçamento da qualificação visual

`qualify-attention` aceita `maximum_commands`, inteiro de1 a64, preservando64 quando omitido. O mesmo navegador contabiliza origem, chegada, volta, sondagem e atualizações de velocidade; etapas não renovam o limite. A recuperação da referência original usa seu orçamento separado e persistente, que deve ser reservado pelo chamador. Esgotar navegação mantém parada e a pendência de retorno, sem certificar qualificação.


### Evidência das sondagens de resposta

Sondagens explícitas de velocidade preservam até dois replays privados em cota própria, para que os movimentos iniciais não consumam toda a evidência antes da medição de resposta. O escritor compartilhado continua limitado por memória e armazenamento e grava após a parada, preservando os resultados negativos e os replays anteriores. Falha de diagnóstico não substitui o resultado do comando ou a recuperação. A categoria registra quadros consumidos pela observação, não todos os quadros do decoder; não certifica exposição, velocidade de cruzeiro ou seguimento físico.


### Preparação na configuração: estados e documentação

O fluxo de área útil e pontos mantém seleção sem atuação, rascunho, aplicação e preparação como ações distintas. A documentação nos dois idiomas descreve presets físicos, posições absolutas locais, capacidade e verificação visual. Os testes acompanham os marcadores interativos e o menu agrupado de atualização.

O acompanhamento anuncia mudanças do ponto atual e da contagem de pontos verificados, preservando o foco na ação de parar. Relógio e horário da última observação permanecem disponíveis para leitura sem anúncios a cada atualização. A árvore de acessibilidade do Chromium e as mudanças de conteúdo foram verificadas; isso não substitui uma avaliação auditiva com leitor de tela.

Sem imagem disponível, o resultado continua mostrando o trabalho e não anuncia uma panorâmica atualizada. Após a conclusão, os detalhes recolhidos preservam a contagem de fotografias e vistas; uma região inicial continua explicitamente distinta do alcance total da câmera. A verificação desta alteração usa dados sintéticos e não certifica nova cobertura, latência ou retorno físico.

Falha ou interrupção do reconhecimento antes de existir um trabalho por ponto permanece visível na seção. O aviso distingue o resultado do mapeamento da panorâmica já salva e orienta uma nova tentativa explícita, sem reiniciar movimento ao abrir a tela.

Após uma transição nativa sem estabilidade confirmada, a navegação pode observar novamente o destino parado, assim como já fazia quando não conseguia observar o movimento. Isso não repete o comando nativo nem certifica chegada pelo timeout: continuam obrigatórias a confirmação de parada, imagem recente, óptica compatível e medição visual dentro da tolerância. Falha de transporte, cancelamento ou parada incerta continuam impedindo a chegada.

O prazo de um pulso finito também é acompanhado durante a espera por vídeo ou análise visual, pelo observador compartilhado de movimento. A solicitação de parada não aguarda o próximo quadro; o trabalho visual em execução continua sendo encerrado antes de liberar o controle. Essa mudança não altera a tolerância de chegada nem substitui a confirmação física de parada. Movimentos absolutos continuam exigindo observação independente da chegada.


### Observação local do último comando PTZ

Os dois endpoints de diagnóstico projetam o tipo do último comando a partir de `last_command.kind` do controlador. A resposta pública conserva apenas estado, tipo, época de movimento e segurança geométrica; identificadores de comando, concessão e preset continuam privados. `control-status` observa essa sequência sem consultar `GetStatus` da câmera. Testes do controlador real com transporte simulado e das rotas cobrem chamada, Stop e ausência de consulta física. Essa correção de observabilidade não certifica, por si, preempção mecânica.


### Operador direto de atenção e retorno qualificado

A configuração direta de `ptz_attention.request` por câmera, fonte e composição
agora consome o mapeamento panorâmico ativo, sem criar um perfil de vistas antigas
quando existe panorâmica selecionada. O contexto público informa `attention` com
qualificação e origem de retorno derivadas da ida e volta verificada da mesma
revisão, fonte, composição e geometria. Evidência incompleta, origem fora da região
mapeada ou referência desatualizada bloqueiam o perfil automático. Consulta de
prontidão e geração do perfil são serializadas por câmera; o retorno automático
reconfere a origem qualificada e a revisão efetivamente resolvida.

O perfil usa a região de suporte existente, preserva pausa e limites de campanha,
e consulta prontidão local sem provocar leitura física a cada evento. Câmeras
sem mapeamento panorâmico continuam usando suas vistas calibradas. A cobertura
inclui a entrada real do operador, proveniência do retorno e recusa sem alternativa
silenciosa. Testes de software não certificam ocorrência real, enquadramento ou
retorno físico nas câmeras; esses aceites permanecem separados.

Validação desta integração: 1.085 testes de atenção e API panorâmica aprovados,
verificação de tipos da extensão de câmeras aprovada. As nove ocorrências de
estilo já existentes no teste de atenção foram conferidas na base e preservadas;
nenhuma ocorrência nova no trecho alterado.


### Enquadramento inicial da panorâmica ao vivo

Sem recorte explicitamente salvo, a panorâmica ao vivo usa a mesma área fotografada
já usada na configuração, pela função compartilhada de apresentação. Recortes
salvos, inclusive a imagem integral e regiões que cruzam a costura, continuam
prioritários. O ajuste muda somente a vista inicial; não grava recorte, altera
coordenadas ou movimenta a câmera.

Regressão reproduzida antes do reparo. Após a correção: 23 jornadas de interface,
11 testes de recorte e verificação de tipos aprovados. Uma jornada adicional com
fotografia preservada confirmou o enquadramento offline; não certifica vídeo ao
vivo, precisão de registro ou nova chegada física.


### Seleção direta de composição panorâmica no operador

A configuração direta de atenção oferece os mapeamentos panorâmicos do catálogo,
inclusive quando a câmera não tem vistas antigas. A existência de um mapeamento
é distinta de sua qualificação física de atenção. Fonte incompatível, múltiplos
mapeamentos na composição ou qualificação pendente mantêm o aviso de bloqueio;
uma panorâmica aplicada impede a alternativa silenciosa para vistas antigas.
Sem panorâmica aplicada, as vistas calibradas existentes continuam disponíveis.

O catálogo também informa a disponibilidade da consulta panorâmica obrigatória.
Sem ela ou sem o diagnóstico local do controle, a configuração direta não parece
pronta. A origem de retorno verificada só é descrita quando o mapeamento está
qualificado; estas informações de interface não substituem as validações atuais
do servidor no despacho. Validação: 62 testes de API, nove jornadas de interface,
tipos, análise de estilo e build da extensão aprovados, sem movimentos físicos.

### Nova verificação de preset reprovada

Quando o reconhecimento repete a ida e volta de um preset já localizado e essa
verificação falha, sua qualificação anterior passa a exigir revalidação. O ponto
continua na imagem com sua posição e evidências preservadas, mas deixa de ser
oferecido como referência pronta. A invalidação usa a revisão, fonte, geometria
e destino congelados; não afeta outra fonte nem uma observação posterior.
Falha antes da visita não contradiz o retorno antigo, e falha ao restaurar a
origem não desfaz um destino que acabou de ser verificado.

A regressão reproduziu o marcador incorretamente pronto antes da correção.
Após o reparo, 181 testes de preparação, persistência, recuperação e API passaram;
outros 40 testes de recursos e catálogo também passaram. Validação de software
não certifica a repetibilidade física do preset que motivou a correção.

### Interrupção nas etapas de preparação

O Stop foi exercitado em nove fronteiras da preparação, da localização inicial
ao retorno à origem, incluindo uma resposta de criação de preset que só chega
depois da interrupção. Nenhum movimento ou criação adicional atravessa a parada;
o recurso já criado é reconciliado e o destino já verificado é preservado.
Os 50 testes do worker passaram. Essa validação determinística complementa a
recuperação física parcial observada, sem certificar latência ou interrupção
mecânica durante movimento.

### Renovação da imagem entre consultas de navegação

Quando uma imagem recém-localizada envelhece entre a preparação e a seleção do
destino, o navegador pode renovar a observação pela verificação de continuidade
já existente. Isso exige o mesmo quadro, contador de comandos e recibo de Stop;
a época do controle é conferida antes e depois da renovação. A imagem renovada
passa novamente pela localização e pelo limite de um segundo. Mudança de quadro,
comando, recibo ou estado mantém a janela completa; falhas não reaproveitam a
qualificação antiga. Cancelamento durante a consulta impede outra localização.

A espera redundante e o cancelamento tardio foram reproduzidos antes das
correções. Passaram 1.339 testes do navegador, panorâmica ao vivo e atenção,
incluindo 13 cenários novos, e seis testes da verificação de continuidade.
A revisão de código não encontrou impedimento. Não houve atuação física nesta
validação; a redução de latência ainda deve ser medida no hardware. Os limites
de parada, continuidade e frescor não foram ampliados.

### Refinamento após resposta inicial de um sentido

Uma sequência de pulsos sem efeito após inverter o sentido não comprova que o
mesmo atraso se repete em cada movimento. Depois da primeira resposta medida,
o ajuste fino considera também a hipótese de resposta sem esse atraso e usa o
menor pulso previsto. Se a câmera continuar parada, a observação permite manter
a compensação existente. A validação dos dados, os limites de comandos e de erro,
e a rejeição de divergência permanecem ativos.

A divergência foi reproduzida em teste a partir de uma sequência observada na
Frente. O caso com atraso transitório e os casos com atraso permanente passaram,
junto de 1.340 testes de navegação, panorâmica ao vivo e atenção. O cenário com
atraso permanente exige uma observação adicional dentro do mesmo orçamento.
A alteração ainda depende de confirmação física; a comparação interrompida
não comprova a meta de ganho de velocidade.


### Qualificação supervisionada da Garagem pelo consumidor

Na revisão 87f2b7c6, um mapeamento da panorâmica atual foi aplicado temporariamente
e qualificado pelo serviço de atenção, com os demais fluxos automáticos desligados.
A única ida e volta levou 19,989 segundos: origem 0,568 pixel, chegada 3,470 pixels
e retorno 0,528 pixel na análise de 960 pixels, dentro da tolerância de 12 pixels.
Foram dois comandos, sem refinamento ou recuperação adicional. O registro mostra
preset de Entrada na ida e posição absoluta na volta; não comprova ida absoluta.
O desvio de 27,408 pixels da referência nativa é distinto do erro do alvo final.

O catálogo de atenção reconheceu o mapa aplicado como pronto e qualificado, sem
erros parciais. As fotografias foram inspecionadas pelo responsável e por revisor
somente leitura: deslocamento visível e enquadramento original restaurado; a parte
inferior do veículo continua parcialmente cortada. O serviço terminou com retorno
verificado, parada confirmada e nenhuma recuperação pendente. O controle global
ficou livre com Stop como último comando, mas ainda informou movimento e geometria
insegura; essa inconsistência permanece pendente.

A configuração anterior foi restaurada integralmente, os 35 fluxos ficaram desligados
e o mapeamento temporário foi desativado, preservando o trabalho e suas evidências.
Este resultado não certifica preempção, acionamento por evento real, permanência,
marcador nativo, precisão métrica da planta ou ganho da correção de latência.

### Interrupção e retomada do preparo na Frente

Na mesma implementação 87f2b7c6, o retorno após verificar o primeiro de dois
presets foi interrompido pelo serviço de preparação. O Stop foi solicitado
43 milissegundos após o aceite do comando nativo. A imagem parada foi localizada
entre o ponto verificado e a vista inicial, confirmando deslocamento interrompido;
o recibo do comando, isoladamente, não foi usado como prova de movimento.

A recuperação explícita restaurou a vista inicial sem retomar os itens. Depois,
o mesmo trabalho concluiu somente o segundo ponto, preservando integralmente o
resultado do primeiro. Os erros finais foram 3,793 e 2,266 pixels na análise de
960 pixels. Retorno final, parada, limpeza do recurso temporário e inventário
original foram conferidos. Não houve comando de movimento entre o pedido de Stop
e a fotografia parada, anterior à recuperação explícita.

O Chrome mostrou a recuperação pendente e, após recarregar, reencontrou o trabalho
com o segundo ponto em execução; ao final mostrou dois pontos verificados. Este
ensaio comprova esse percurso na Frente. A interrupção equivalente na Garagem,
a validação com leitor de tela e a comparação completa de desempenho permanecem
pendentes; não se infere aceite integral da configuração a partir deste resultado.


### Atalhos de preset da Frente pelo navegador

Na revisão carregada 87f2b7c6, os seis presets elegíveis do catálogo canônico
apareceram como marcadores discretos na panorâmica ao vivo. Uma sessão real do
navegador foi localizada e alinhada; os marcadores permaneceram visíveis sobre o
vídeo atual. Dois cliques, em “Rua em frente” e depois “Aproximação da frente”,
executaram um GotoPreset cada, sem ContinuousMove ou refinamento. Cada sequência
terminou com parada qualificada, sem erro, em aproximadamente 8,74 segundos.

Os desvios dos centros nativos observados foram 3,286 e 3,380 pixels na análise
de 960 pixels. O retorno ficou a 0,651 pixel da origem observada antes do ensaio.
As imagens foram inspecionadas: deslocamento evidente para a rua, enquadramento
útil e retorno coerente com portão, fachada, pavimento e limites da sobreposição.
O ramo de atalho registra observação nativa, não qualificação de alvo livre;
os campos `verified` e `arrival_verified` permaneceram falsos por esse contrato.

A sessão foi encerrada e a transmissão Wide, única habilitada no ensaio, foi
restaurada. A configuração final correspondeu integralmente à recebida; nenhum
reinício ocorreu. O controle terminou livre, com Stop como último comando,
movimento desconhecido e geometria ainda insegura. Esse estado global não deve
ser promovido a estabilidade apenas pelo recibo de Stop.

O ensaio comprova esses dois atalhos por clique e a sobreposição observada, sem
certificar teclado/toque físico, interrupção durante movimento, eventos reais,
permanência ou prioridade. O mapeamento aplicado da Frente continua rejeitado
por `panorama_reference_invalid`, sem qualificação de atenção. Os timestamps
físicos das capturas não foram verificados; o buffer de requisições do navegador
foi truncado, preservando-se os resultados do serviço, replays e imagens.

## Sondagens direcionais — validação de software, 07/11/2026

A atenção conserva observações direcionais qualificadas mesmo quando o ganho
do motor deixou de estar disponível. O reaproveitamento não importa um ganho
a partir dessas observações nem renova sua idade; preserva os vínculos, limites
e confirmações de parada existentes. Falhas de controle ou parada impedem
a retenção. Os registros explicam sondagem, direção, reaproveitamento e seleção
de aproximação nativa. Os campos são aditivos e não alteram a política de presets.

A regressão reproduziu a perda de direção sem ganho e passou após a correção.
Os testes focados de atenção, navegação, direção e catálogo somaram 1.349 casos
aprovados. Ganho de tempo e redução de inversões ainda exigem comparação física;
essa validação não amplia cobertura nem certifica precisão mecânica.

Na Frente, seis trajetos comparáveis chegaram dentro de 12 pixels nas versões
anterior e candidata, com imagens preservadas. As medianas foram 8,15 e 8,42 s;
os destinos utilizaram movimentos nativos, sem sondagens. Isso não demonstra
ganho de velocidade da retenção direcional. O retorno final da candidata
excedeu o prazo existente de 30 s após dez comandos; a parada foi confirmada.
A recuperação ordinária confirmou o repouso em 4,55 s, sem novos movimentos,
com erro de 10,98 pixels. O perfil contínuo foi retomado sem falha.

O diagnóstico desse retorno registrou direção horizontal qualificada e direção
vertical indisponível porque as três observações estavam fora da região angular
permitida. A comparação de retorno é inconclusiva: o runtime anterior tinha
resposta reutilizável de operações anteriores; a candidata iniciou após reinício.
Os ensaios físicos adicionais de preempção foram suspensos conforme o critério
de parada do lote. Permanecem pendentes o aceite integral de retorno/preempção
e a demonstração de economia em ocorrências naturais com sondagem.

## Pausa de movimentos automáticos na panorâmica — 07/11/2026

- A barra da câmera mostra o estado da automação e permite pausa temporária, retomada antecipada e pausa sem prazo. Abertura, zoom e arraste da panorâmica não suspendem movimentos.
- Intenções manuais válidas suspendem movimentos automáticos no controlador do dispositivo; após parada confirmada inicia-se prazo de 120 segundos. Novos destinos renovam o prazo e conclusões antigas não alteram a suspensão atual.
- Detecção permanece ativa. A retomada considera interesse ainda válido ou retorna ao repouso, respeitando falhas, manutenção e recuperação física pendente.
- Suspensão e revisão persistem no servidor; contagem em execução usa relógio monotônico. O estado é compartilhado entre fontes do mesmo dispositivo e abas, com rejeição de ações desatualizadas.
- Validação física e limites do ensaio ficam no registro externo da tarefa; testes virtuais não certificam chegada física sob chuva ou perda de localização.

## Confiabilidade da atenção por eventos — 07/11/2026

- Diagnósticos da navegação passam a ser arquivados por comando, com vínculo à referência, tempos de entrada, sondagem, aproximação e verificação disponíveis no traço existente. A rotação das oito operações recentes não elimina esses arquivos. Resultado anterior não certifica comando novo.
- Ocupação por outro controlador adia a aquisição, sem disputar controle, consumir cota de movimentos ou entrar em falha permanente. Ao liberar, somente eventos ainda atuais são elegíveis. Falhas de transporte, parada e recuperação não recebem essa retomada automática.
- O consumidor conserva a causa e os tempos da confirmação de parada. Perda explícita de observação na própria câmera durante aquisição de um destino fixo pode preservar interesse regional até o limite de estabilização; após chegada comprovada aplica-se a espera configurada. Isso não comprova presença do objeto nem reúne identificadores distintos. Saída pelas bordas, movimento observado e encerramento de origem ambíguo mantêm o comportamento anterior.
- Etapa, tipo e código disponível da falha acompanham os registros de aquisição, retorno e chegada. Exceções sem código permanecem identificadas como desconhecidas.
- Verificação virtual: 1.957 testes aprovados, incluindo disputa, expiração, preempção, pausa, prazo limitado e persistência além da rotação. O perfil continua pausado e o pipeline desativado. Esta alteração não foi carregada no servidor nem validada fisicamente; ganho de tempo e continuidade em ocorrências naturais permanecem pendentes.

## Sondagem curta e retomada da atenção — 08/11/2026

- Uma duração curta previamente medida pode ser reutilizada no sentido já escolhido pelo navegador, inclusive o sentido padrão quando não há votos suficientes para orientar a sondagem. O registro não escolhe sentido, não fornece ganho nem amplia capacidade; permanecem as restrições de idade, região, proximidade e duração.
- O retorno inicial excedeu o prazo total de navegação durante identificação vertical. A recuperação posterior confirmou o repouso e a parada; os trajetos e estados iniciais são diferentes, portanto não constituem comparação de desempenho.
- Correção carregada, atenção e pipeline da campanha retomados com as regras anteriores. A relação experimental pessoa–carro foi compilada e validada em replay; sua aplicação e a mudança do prazo total continuam pendentes de confirmação específica.
- Passaram 1.068 testes direcionados e sete cenários de replay dos operadores. Ganho de tempo em sondagens, detecção natural da relação e cobertura integral permanecem sem comprovação. Evidências e estado corrente estão no diretório externo da campanha `ensaio-diurno-20261108/recuperacao-e-relacoes`.

### 10/11/2026 — escolha da aproximação nativa

A seleção compartilhada passa a preferir a referência nativa qualificada mais próxima do alvo sem exigir redução de 50% ou ganho de 2 graus. Mantém margem angular equivalente a um pixel de análise e evita recall quando a posição atual já está dentro da tolerância final. Parada, validade da referência e comprovação visual da chegada permanecem obrigatórias. Validação: 1226 testes de navegação/referências/atenção passaram; retorno físico observado com parada confirmada. O ganho de tempo em aproximações pequenas permanece em avaliação; isso não certifica cobertura da panorâmica.


## Geração assistida por fonte — 12/12/2026

O preparo consulta a câmera sem comandar movimento. A confirmação de funções
sem leitura vale para uma tentativa e a aplicação consulta as condições outra
vez antes de mover. Uma automação ativa bloqueia o giro. Cada tentativa nova
guarda a foto inicial antes do movimento. A foto pode ser usada se a captura
ou a montagem falhar, preservando uma imagem em uso até a escolha explícita.
Cancelar interrompe a publicação. O mapeamento de posições é opcional.

Uma instalação isolada com a Tapo da Garagem produziu uma panorâmica parcial
com 17 originais conectados. Centro e expansão inferior foram preservados e
houve avanço nos dois lados, aquém das duas metas laterais. A montagem passou
na validação geométrica. Imagem, máscara e miniatura foram reabertas. A câmera
parou e os oito presets permaneceram iguais. A verificação de retorno falhou
com erro visual final de 5,43 pixels. A cobertura integral, a prontidão do
controlador e a calibração de apontamento seguem sem aprovação.

Após essa captura, o executor regional passou a encurtar o próximo passo
quando diminui o suporte visual e a usar velocidade fina em inversões curtas
perto do destino, se disponível. A primeira ligação recusada continuou
recusada na reprodução local.

No reteste da Garagem, a montagem usou os 28 originais e passou na verificação
geométrica. A direita avançou de 0,419 para 0,866, a esquerda caiu de 0,310
para 0,220 e a extensão inferior chegou a 0,243. As medidas são deslocamentos
na imagem de análise. As posições iniciais das duas rodadas diferiram em pan.
A captura consumiu os 30 comandos de aquisição e dois de retorno. A câmera
parou e os oito presets ficaram intactos. O pulso fino de 80 ms cruzou a
referência vertical e o erro final foi de 6,19 pixels. A panorâmica segue
parcial e o retorno permanece sem confirmação.

A extensão da primeira lateral passou a aproveitar a posição da última foto
estável dessa faixa quando há posição absoluta válida e localização visual.
O primeiro pulso fino pode cair para 50 ms após retorno absoluto confirmado
por duas observações coerentes. Essas duas mudanças foram testadas em
simulação e ainda precisam de validação física. A Frente ficou fora da rodada.

Com o vídeo centralizado local indisponível, é possível obter uma foto da
mesma fonte habilitada. Essa foto encerra a geração antes de mover a câmera.
A captura estática isolada salvou e reabriu a imagem da Garagem em 2880 × 1620
com o serviço de transmissão desligado e sem comandos de movimento.

### Integração ao primeiro uso — 12/12/2026

Uma instalação limpa de desenvolvimento em `a26256cb`, com a lógica de
varredura de `f67eed1c` integrada localmente, recebeu autorização para uma
única varredura da Garagem. A descoberta, a escolha do vídeo e a confirmação
de controle pela interface precederam a captura. Sem reconhecimento de
posições. As oito posições salvas foram conferidas antes e depois.

O trabalho `24cc12d4f6fa440e9ff48aa2e3a304a1` preservou a imagem central e
publicou uma referência parcial com 24 originais conectados. A montagem foi
aprovada geometricamente. A imagem, a máscara e a miniatura abriram.
O avanço medido foi de 0,232 à esquerda, 0,859 à direita e 0,227 abaixo.
A região esquerda ficou aquém da meta. A cobertura integral, o controlador
e a calibração de apontamento continuam sem aprovação.

O comando 26 procurou a última posição estável da esquerda. A câmera informou
essa posição, mas houve uma lacuna de 1,065 s entre os quadros 2717 e 2718.
A perda de continuidade invalidou a transição visual. A reprodução local
confirmou a recusa. Não há diagnóstico da origem da lacuna. O sistema parou,
sem novo deslocamento nem tentativa de retorno. A leitura final confirmou
a posição lateral. O pulso fino de 50 ms não foi exercitado nessa captura.
A autorização foi consumida. Não houve outra varredura.

O roteiro de primeiro uso distingue essa parada de uma tentativa de retorno
com erro visual. O próximo passo técnico é reproduzir a perda da transição
durante o deslocamento absoluto em simulação, com o mesmo limite de continuidade.
A posição informada isoladamente não autoriza novo movimento.
