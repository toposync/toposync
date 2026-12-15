# Onboarding até a primeira notificação com imagem

Na raiz do projeto, com as dependências locais instaladas, execute a rodada
rápida em uma janela de 1440 × 1000 com câmera virtual. Após editar a
interface de uma extensão, recompile-a antes de executar a rodada. Para
Câmeras, use `node scripts/build-extension-ui.mjs cameras`.

```sh
npx playwright test --config playwright.onboarding.config.js
```

O roteiro cria uma conta local, dá nome ao primeiro espaço e desenha um
ambiente. Confere a persistência de quatro paredes e uma área. A ferramenta
Câmera abre o cadastro. A descoberta ONVIF consulta uma câmera virtual e a
transmissão padrão precisa entregar quadros decodificados no navegador.

Em seguida, o teste percorre os cinco itens da ficha, posiciona a câmera,
salva uma foto de referência, associa quatro pares de pontos e confirma o mapa.
Cria **Pessoas e pets por proximidade** desativado, revisa a receita e ativa o
fluxo. Exige processamento observado para a mesma câmera e fonte, abre o aviso
no histórico do fluxo, compara os bytes da foto após recarregar e pausa o fluxo.
A publicação de vídeo implícita fica fora da contagem de fluxos do usuário.

| Caminho | Variáveis antes do comando |
| --- | --- |
| Percurso principal com mapa e receita recomendada | Sem variáveis extras |
| Dois espaços e dois perfis virtuais, com uma fonte sem mapa compatível | `TOPOSYNC_ONBOARDING_MULTIPLE=1` |
| Detecção simples por endereço de vídeo, sem posicionar ou calibrar | `TOPOSYNC_ONBOARDING_RECIPE=people_simple TOPOSYNC_ONBOARDING_DISCOVERY=manual` |
| Descoberta sem resposta, câmera direta e foto | `TOPOSYNC_ONBOARDING_DISCOVERY=empty TOPOSYNC_ONBOARDING_STREAMING=disabled` |
| Repetir a conferência da foto após reiniciar e entrar de novo | `TOPOSYNC_ONBOARDING_RESTART=1` |

Para reproduzir a jornada guiada de versões antigas que ainda oferecem
o Automático, use `TOPOSYNC_ONBOARDING_LEGACY=1` com a versão correspondente.
Esse modo mantém os testes antigos da atividade, das ocorrências e da bandeja
do Desktop. Ele não habilita o Automático na instalação atual.

## Ler uma rodada e repetir

O terminal imprime o caminho da galeria. A galeria `index.html`, as capturas da
janela inteira e o resultado estruturado `resultado.json` ficam em
`~/.codex/task-artifacts/toposync/onboarding-primeira-notificacao/<execucao>/`.
Confira `status`, `stage`, `reason` quando houver, `locale`, `viewport` e `detectorSource`.
Em `journey: spaces`, a prova completa precisa de `pipeline`, `execution` com
estado `observed`, `notificationId`, `photoHash` e a tela `F12` com o fluxo
pausado. O percurso espacial também exige `panoramaResult.imagesVerified` e
a confirmação do mapa em `M10`. Uma rodada limitada à referência pode concluir
sem fluxo. Um ensaio explícito `clean` pode terminar **bloqueado** por falta
de detector, mesmo quando o teste de consentimento foi aprovado.

As telas com prefixos `E`, `C`, `P`, `M` e `F` registram espaço, câmera,
panorâmica, mapeamento e fluxos. Cada entrada de `frames` traz ação,
resultado, arquivo e tempo. `milestonesMs` mede os marcos desde o início do teste.
`interactions` soma pressões do ponteiro e Enter, retornos, acessos a links de
ajuda e erros JavaScript. `createShift` e `scanShift` medem o deslocamento
em pixels durante o envio e a busca. A rodada automatizada inclui o tempo de
captura das telas e não mede o tempo de aprendizado de uma pessoa.

Cada invocação cria um diretório privado, dados novos, servidores próprios e
um contexto de navegador vazio. A rodada usa autenticação real. Para repetir,
execute o comando outra vez. A configuração recusa diretórios fornecidos por
`TOPOSYNC_ONBOARDING_RUN_DIRECTORY`, repetições e tentativas automáticas que
reutilizariam o servidor. A pasta de desenvolvimento `.toposync-data` permanece
fora da rodada. Os arquivos de uma rodada podem conter imagens de pessoas e
dados de acesso da instância. Mantenha-os privados.

O teste recusa portas ocupadas para o servidor, a interface e a câmera virtual
e verifica a disponibilidade de portas de vídeo com a política do produto.
As variáveis `TOPOSYNC_ONBOARDING_BACKEND_PORT`, `TOPOSYNC_ONBOARDING_FRONTEND_PORT`,
`TOPOSYNC_ONBOARDING_RTSP_PORT` e `TOPOSYNC_ONBOARDING_ONVIF_PORT` definem as portas.
Os valores padrão são 18173, 15173, 18554 e 18555, respectivamente.

## Conferir os dois idiomas

`TOPOSYNC_ONBOARDING_LOCALE` define o idioma do navegador da rodada. Aceita
`pt-BR` (padrão) e `en`. Para testar em inglês na janela estreita, execute

```sh
TOPOSYNC_ONBOARDING_LOCALE=en TOPOSYNC_ONBOARDING_VIEWPORT=390 \
npx playwright test --config playwright.onboarding.config.js
```

No perfil virtual, o teste preenche o nome de usuário, troca o idioma na tela de
criação da conta e volta ao idioma inicial. Confere o atributo `lang` da página
e a preservação do nome digitado. Em cada captura da jornada, procura chaves de
tradução expostas, parâmetros sem preencher e frases conhecidas no idioma errado,
inclusive nos rótulos acessíveis. A rodada completa também confere o idioma
após recarregar a página.

Para comparar os textos, repita a mesma rodada com o outro idioma, mantendo
a largura, a câmera, a descoberta e o detector. A galeria acompanha o idioma
da rodada. Os identificadores, nomes de arquivo e valores de `status` permanecem
estáveis para comparar os resultados.

## Critérios de descoberta da primeira câmera

No cenário virtual padrão, a busca do servidor fica limitada ao próprio computador.
A câmera de teste ignora as consultas dos primeiros três segundos. Ela só responde
a uma nova tentativa. O navegador e o servidor usam a busca normal do produto.
O atraso reproduz o silêncio temporário da rede sem abrir a janela de permissão
do sistema. A câmera simulada fornece um perfil de vídeo do servidor RTSP da rodada.

| Como executar | O que precisa acontecer |
| --- | --- |
| Padrão ou `TOPOSYNC_ONBOARDING_DISCOVERY=auto` | Nenhuma consulta antes do clique. Uma única requisição do navegador, botão de busca desabilitado enquanto aguarda, orientação sobre rede local e alternativa manual disponível. O servidor repete a consulta e a câmera aparece uma única vez. |
| `TOPOSYNC_ONBOARDING_DISCOVERY=empty` | A câmera virtual permanece em silêncio até o fim da busca. A tela permite repetir ou informar o endereço do vídeo. O teste prossegue pelo endereço até o aviso com foto. |
| `TOPOSYNC_ONBOARDING_DISCOVERY=manual` | A rodada entra diretamente pelo endereço, sem descoberta de aparelhos. Com um perfil ONVIF, ainda consulta os vídeos no aparelho configurado. |
| Perfil físico ONVIF em `auto` | Buscar na rede real, escolher um único aparelho compatível com o endereço previamente conferido e validar o preenchimento automático antes de usar as credenciais. Se o aparelho faltar ou a lista for ambígua, interromper a rodada. Um perfil com apenas RTSP segue pelo endereço do vídeo. |

Use as capturas `C03`, `C04` e `C05` para conferir a espera, o resultado e a
escolha, quando aplicáveis. Somente a escolha explícita abre o cadastro.
Confira o bloco `discovery` em `resultado.json`. No ensaio virtual com resposta
tardia, espere a primeira resposta perto de 3,2 segundos e o término perto
de 4,8 segundos. Sem respostas, a coleta dura até quatro rodadas de 1,6 segundo.
O tempo total da tela inclui também a fila e o transporte. A contagem de
dispositivos reais depende de quem respondeu. Não use uma quantidade fixa para
decidir se uma rede está funcionando.

As verificações complementares cobrem liberação tardia, acesso negado pelo
sistema ou pela conta, falha de rede, ausência de destinos, resultados parciais,
câmeras já cadastradas, cache, concorrência, nomes repetidos e respostas
atrasadas após troca de câmera ou escolha manual.

```sh
.venv/bin/python -m pytest -q tests/test_camera_onvif_discovery.py tests/test_camera_onvif_discovery_api.py tests/test_auth_local.py
node --test extensions/cameras/ui/tests/onvifDiscovery.test.cjs extensions/cameras/ui/tests/cameraVideoPanel.test.cjs
```

Na validação do aplicativo instalado, usar um perfil de teste do sistema que
ainda não decidiu a permissão. Conferir a primeira busca após permitir o acesso,
a recusa e a recuperação por nova busca. Registrar esse resultado separadamente
das rodadas virtuais e do navegador de desenvolvimento.

## Comparar a tela e a disponibilidade do detector

Para rever duas rodadas lado a lado, passe apenas os nomes das duas pastas
impressas pelo teste, na ordem desejada.

```sh
node e2e/compare-onboarding.mjs NOME_DA_PASTA_ANTERIOR NOME_DA_PASTA_NOVA
```

O comando cria uma página privada na mesma pasta principal das galerias e
imprime o caminho. Ela abre sem servidor e usa os arquivos originais. Mantenha
as duas pastas no lugar. Escolha a etapa na lista ou use as setas do teclado.
Em comparações bilíngues, cada coluna identifica o idioma da respectiva rodada.
Os controles usam o idioma da primeira pasta. O comparador considera as
rodadas antigas sem `locale` como português do Brasil.
Ao comparar o roteiro anterior com o de espaços, o comparador agrupa somente
etapas equivalentes. Identifica as etapas novas, as retiradas e as que
ficaram sem captura.
Confira o perfil, o tamanho da janela e o detector antes de atribuir uma
diferença ao produto. As primeiras galerias de diagnóstico não registravam
todas essas condições.

| Rodada | Variáveis antes do comando |
| --- | --- |
| Tela larga com a instalação disponível | Nenhuma. O modo padrão é `auto`. |
| Tela estreita de 390 × 844 | `TOPOSYNC_ONBOARDING_VIEWPORT=390` |
| Exigir pesos já disponíveis | `TOPOSYNC_ONBOARDING_MODEL=ready` |
| Primeiro acesso sem pesos e sem download | `TOPOSYNC_ONBOARDING_MODEL=clean` |

Para comparar larguras, mantenha o mesmo cenário de câmera e detector nas duas
execuções. A janela estreita exercita a disposição dos controles no navegador.
Um ensaio em aparelho físico é uma verificação separada.

```sh
TOPOSYNC_ONBOARDING_MODEL=ready TOPOSYNC_ONBOARDING_VIEWPORT=1440 \
npx playwright test --config playwright.onboarding.config.js

TOPOSYNC_ONBOARDING_MODEL=ready TOPOSYNC_ONBOARDING_VIEWPORT=390 \
npx playwright test --config playwright.onboarding.config.js

TOPOSYNC_ONBOARDING_MODEL=clean \
npx playwright test --config playwright.onboarding.config.js
```

Antes de iniciar o servidor, a configuração consulta o resolvedor real da
extensão de visão para `rfdetr_det_medium`. Em `auto` ou `ready`, o resultado
`extension` indica que ele encontrou os pesos locais da extensão. Para usar um
arquivo ONNX específico, defina `TOPOSYNC_ONBOARDING_DETECTOR_ARTIFACT` com
seu caminho fora dos dados da aplicação. A rodada copia o arquivo para seus
próprios dados e verifica que ele foi selecionado (`supplied`). O modo `ready`
interrompe a configuração se o arquivo estiver ausente. A inferência efetiva é
verificada durante a jornada.

Em `clean`, uma cópia privada da extensão e de seus manifestos impede que o
resolvedor encontre os pesos ao lado do manifesto original. A rodada confirma
a ausência (`missing`) e exige que a receita informe a falta do modelo.
O modo recusa um detector fornecido. Quando a preparação está disponível,
o teste abre o consentimento, cancela e confirma que o fluxo ainda não pode ser criado. Para testar a preparação real, **somente com autorização para
baixar e preparar o modelo neste computador**, execute uma rodada separada.

```sh
TOPOSYNC_ONBOARDING_MODEL=clean TOPOSYNC_ONBOARDING_INSTALL_MODEL=1 \
TOPOSYNC_ONBOARDING_TIMEOUT_MINUTES=60 \
npx playwright test --config playwright.onboarding.config.js
```

O limite total da rodada rápida é 20 minutos. A variável de duração aceita de
1 a 60 minutos. As esperas individuais continuam limitadas.

## Cena virtual e verificação espacial

O perfil virtual usa a imagem RTSP de exemplo do repositório e os quatro pares
de mapeamento correspondentes. Ele exercita a referência de imagem única. Para
usar vídeo em loop, defina `TOPOSYNC_ONBOARDING_VIDEO` e configure os pares para
esse vídeo em um perfil local chamado `virtual`. O detector e o armazenamento
usam o servidor real da rodada.

O publicador local usa a mesma cena do início até a ativação. Em seguida,
alterna a imagem com o quadro de espera para exercitar o filtro de movimento.
No cenário com dois perfis, ambos reaproveitam a mesma cena com identificadores
de fonte distintos. O registro é produzido pelo detector e pelo servidor.
A simulação não comprova cobertura física. Para validar os limites
da área, use vídeo autorizado com intervalos conhecidos de chão vazio, pessoa
fora, passagem dentro, saída e nova entrada. Fixe a área e os pontos antes do
ensaio. Confira se há detecção também fora da área antes de interpretar a
ausência de um aviso. A análise dessas fases exige verificação adicional.

## Câmera real e correspondências do mapa

```sh
TOPOSYNC_ONBOARDING_CAMERA=garagem \
TOPOSYNC_ONBOARDING_CAMERA_CONFIG=/caminho/privado/cameras-locais.json \
npx playwright test --config playwright.onboarding.config.js
```

O arquivo local tem os nomes dos perfis como chaves. Um perfil aceita `name`,
`onvif` (com `xaddr`, `username` e `password`) ou `rtsp`. A opção `scan`
solicita a varredura física da panorâmica. A busca de câmeras na rede é
controlada separadamente por `TOPOSYNC_ONBOARDING_DISCOVERY`. Em `xaddr`,
inclua o endereço completo do serviço, inclusive a porta anunciada pela câmera.
Reserve esse perfil para uma sessão física autorizada. No aplicativo da câmera,
desative o rastreamento de pessoas, a ronda e o retorno automático. Verifique
se a câmera está livre e se outro controlador está movimentando a lente.
Movimentos inesperados pedem interrupção e conferência do controle antes de
tentar novamente. A confirmação de controle exclusivo cabe à pessoa presente.
Para limitar a rodada à imagem de referência, use
`TOPOSYNC_ONBOARDING_PANORAMA_ONLY=1`. Use
`mappingPoints` para os pares de pontos reais da cena. Cada par contém `plan` e
`image`, ambos no formato `[horizontal, vertical]`, como frações de 0 a 1
medidas a partir do canto superior esquerdo de cada vista. A área se chama
`Garagem` por padrão. O teste para com a galeria disponível se o cenário
precisar de uma correspondência ou se o produto bloquear a etapa.

### Confirmar uma única varredura

Para acompanhar uma câmera móvel cujo estado de automação não pode ser lido,
use `"scan": true` no perfil e defina `TOPOSYNC_ONBOARDING_WAIT_FOR_OPERATOR=1`
com `TOPOSYNC_ONBOARDING_PANORAMA_ONLY=1`. A primeira opção faz o teste
aguardar. A autorização não fica salva na configuração da câmera.

1. Confira o vídeo em `C10.png`, o enquadramento de partida e as
   posições salvas. Siga o [protocolo físico](../docs/panorama/protocolo-aceitacao-fisica.md).
2. Se tudo estiver confirmado, escreva o nome exato do perfil, por exemplo
   `garagem`, no arquivo `confirmar-varredura-uma-vez` dentro do diretório novo
   indicado no terminal. O prazo é de três minutos. O teste consome o arquivo
   antes de consultar a câmera. A confirmação expira com a rodada.
3. A interface consulta as condições antes de iniciar. Uma automação ativa,
   a necessidade de uma posição temporária ou a falta de autorização impede
   a varredura assistida. O teste não solicita o reconhecimento de posições.
4. Confira a galeria e `resultado.json`. A imagem, a miniatura e a máscara
   devem abrir e coincidir com os arquivos salvos. Em uma panorâmica, o teste
   confere também a assinatura de cada original, a inclusão na montagem,
   os comandos executados e a verificação visual do retorno, quando disponível.
   Uma foto de contingência, cobertura ainda pendente ou retorno
   sem comprovação deixam a varredura **inconclusiva** e reprovam o teste.
   Não repita nem mova a câmera para corrigir um retorno inconclusivo.

Para exercitar confirmação, bloqueio, interrupção, troca de referência e
retorno sem acesso físico, use
`npx playwright test --config playwright.source-panorama.config.js`.
Cada execução cria uma pasta `panorama-interface-*` na mesma raiz de evidências.
Essa simulação pode verificar o roteiro e as mensagens, mas só uma captura
física permite avaliar a cobertura real e o retorno da câmera.

Em uma câmera móvel, use `"scan": false` e `"expectMovablePhoto": true`
no perfil para testar o limite da foto única. Informe os quatro pares de pontos
e deixe `TOPOSYNC_ONBOARDING_PANORAMA_ONLY` desligado. O diagnóstico verifica
que a interface salva o mapa, explica a necessidade de uma panorâmica e não
oferece configurar o aviso por área. O resultado esperado na galeria é
**bloqueado**. Essa rodada não comprova movimento, retorno ou detecção.

Mantenha o arquivo que contém credenciais fora do repositório. Na rodada
completa, aguarde a confirmação de execução do fluxo. Passe pela área mapeada
com os pés visíveis e permaneça alguns segundos à vista da câmera. A rodada
física aguarda até dez minutos. Verifique a passagem, o enquadramento e a
área antes de atribuir a causa de uma falha ao detector.

A rodada completa exige abrir a ocorrência com imagem na interface e reabrir
o mesmo aviso após recarregar o navegador. Os tempos da galeria incluem a
espera pela passagem. Para medir o tempo até o aviso, compare o início da
ocorrência com a criação da notificação no servidor.

## Conferir o acesso direto e a persistência

Para reproduzir a falta do serviço compartilhado em desenvolvimento, use um
perfil novo com a extensão de Transmissões desativada. A câmera virtual deve
apresentar uma foto recente automaticamente. A jornada não deve precisar
alterar as opções avançadas. Para simular uma busca sem resultados, acrescente
`TOPOSYNC_ONBOARDING_DISCOVERY=empty`.

```sh
TOPOSYNC_ONBOARDING_STREAMING=disabled TOPOSYNC_ONBOARDING_RESTART=1 \
TOPOSYNC_ONBOARDING_VIEWPORT=1366 TOPOSYNC_ONBOARDING_HEIGHT=650 \
TOPOSYNC_ONBOARDING_MODEL=ready npx playwright test --config playwright.onboarding.config.js
```

A opção de reinício encerra o servidor da rodada e inicia outro com a mesma
pasta. Após entrar novamente, o teste reabre a foto no histórico do fluxo,
confere o conteúdo da imagem e verifica a persistência da pausa.
O reinício também pode ser usado com a câmera física direta. O teste de desenvolvimento usa arquivos
locais do projeto. No pacote distribuído, `desktop/tests/activity_media.py`
verifica a gravação, leitura após reabrir o catálogo e exclusão com o Python
instalado em dois perfis temporários.

### Servidor do Desktop instalado

Para testar uma distribuição estável candidata, informe em
`TOPOSYNC_ONBOARDING_DESKTOP_PYTHON` o caminho absoluto do interpretador
privado do Desktop nessa máquina. Execute o comando do Playwright no checkout
com o ambiente de testes preparado. No Windows, use o ambiente de desenvolvimento
em `.venv/Scripts`. O interpretador privado serve a interface incluída no pacote.
A opção recusa Preview, descoberta automática e modelo fornecido.
Para usar um Python de testes separado, defina `TOPOSYNC_ONBOARDING_RUNNER_PYTHON`.
No Windows, `TOPOSYNC_ONBOARDING_WINDOWS_PROFILE=normal` ou `long` cria
uma pasta inédita em `%LOCALAPPDATA%\Toposync`. A galeria permanece
no diretório externo da rodada. A opção `TOPOSYNC_ONBOARDING_BUNDLE`
aceita a soma SHA-256 hexadecimal do conjunto de arquivos verificado pela
bancada antes da execução, quando o Git estiver ausente.
Cada rodada cria um perfil privado independente. A instalação de uso normal
pode permanecer aberta em outra porta.

O modo instalado exige endereço manual, conexão direta e detector ausente.
O padrão é a câmera virtual. Para uma física, use um perfil externo com
`name`, `rtsp` e `mappingPoints` e sem `scan` ou `onvif`. Só use esse
modo com enquadramento fixo. Remova as credenciais do perfil descartável
ao encerrar a prova. Use `TOPOSYNC_ONBOARDING_INSTALL_MODEL=1` para o cenário
com download autorizado. Sem essa opção, o teste verifica o adiamento. O
processo do servidor é reiniciado pela rodada completa. A abertura do Desktop
pelo atalho e o comportamento da bandeja precisam de validação nativa separada.

### Primeiro aviso tardio no Desktop legado

As provas de aviso nativo e espera abaixo pertencem à jornada do Desktop
anterior. Selecione `TOPOSYNC_ONBOARDING_LEGACY=1` para executá-las.

Para o cenário virtual com espera, aponte `TOPOSYNC_ONBOARDING_MEDIAMTX`
para o executável local do servidor de teste e `FFMPEG_EXE` para o publicador.
Ambos são exclusivos do simulador. Defina `TOPOSYNC_ONBOARDING_PASSAGE_SECONDS`
entre 1 e 480 (por exemplo, 300) e `TOPOSYNC_ONBOARDING_TIMEOUT_MINUTES=60`.
O publicador mantém a conexão, começa com a imagem desfocada e libera
a imagem de teste ou o vídeo local no instante solicitado. Para uma câmera
real, aguarde a instrução de passagem. Uma ocorrência prematura invalida
a prova tardia. Com `TOPOSYNC_ONBOARDING_CHROME=1` e `--headed`, acompanhe
a rodada no Chrome instalado.

Use `TOPOSYNC_ONBOARDING_CHECK_REVIEW=1` em uma rodada local sem modelo
para medir também duas novas verificações pelo botão da revisão.
Confira na galeria os tempos em milissegundos de consulta e preparo do
detector e, a partir do início da observação do teste, da liberação da
passagem, do primeiro registro, da notificação e da exibição. A leitura
independente do histórico não abre a tela do aviso. A aprovação exige que
a interface mostre o mesmo registro por conta própria e que os bytes da
foto persistam após o reinício.

### Aviso com as abas fechadas

No cenário com o Python do Desktop instalado e bandeja disponível, use
`TOPOSYNC_ONBOARDING_NATIVE=1` e `TOPOSYNC_ONBOARDING_PASSAGE_SECONDS=151`.
A rodada abre o controlador em um perfil exclusivo. Deixe a área vazia até
“Pode passar agora”. O teste fecha as abas antes da passagem e confere um
único pedido de aviso do controlador, a ocorrência, o aviso interno e a foto
após reiniciar. O arquivo `desktop-banner` indica um pedido à bandeja.
Confira separadamente se o sistema exibiu o aviso e se o clique abriu a lista.
Não compartilhe o diretório ativo, que pode conter uma prova de abertura
temporária e imagens privadas.
