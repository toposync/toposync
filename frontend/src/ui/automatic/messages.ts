const messages = {
  automaticOn: ["Automatic is on", "Automático ligado"],
  awaitingCameras: ["Waiting for cameras", "Aguardando câmeras"],
  liveDetection: ["Detect people on enabled cameras, including new ones", "Detectar pessoas nas câmeras habilitadas, inclusive nas novas"],
  liveHint: ["Live detection adds positions to the floor plan after mapping. Photos and presence alerts require a separate activity.", "A detecção ao vivo mostra posições na planta após o mapeamento. Fotos e avisos de presença dependem de uma atividade separada."],
  lastDetection: ["Last detection at {time}", "Última detecção às {time}"],
  detecting: ["Detecting in the image", "Detectando na imagem"],
  mapped: ["Mapped", "Mapeada"],
  mapCamera: ["Map camera", "Mapear câmera"],
  excluded: ["Excluded in camera settings", "Excluída nas configurações da câmera"],
  disabledCamera: ["Camera disabled", "Câmera desativada"],
  capacity: ["Waiting for processing capacity", "Aguardando capacidade de processamento"],
  detector: ["Prepare the detector on the processing server.", "Prepare o detector no servidor de processamento."],
  ownerReview: ["Owner review required", "Aguardando revisão do proprietário"],
  notices: ["View notices for this protection", "Ver avisos desta proteção"],
  sourcePreparationChanged: ["The camera view or map changed. Edit this activity and review the area again.", "A imagem da câmera ou o mapa mudou. Edite a atividade e confira a área novamente."],
  refinements: ["Refinements", "Refinamentos"],
  shortcutUnavailable: ["This saved camera or area is unavailable for Automatic. Save its configuration or enable the required extension before trying again.", "Esta câmera ou área salva está indisponível para Automático. Salve sua configuração ou habilite a extensão necessária antes de tentar novamente."],
  reviewFlow: ["Review changed result", "Revisar resultado alterado"],
  reviewFlowHint: ["The activity changed. Review its place and observation above before reconnecting this manual flow. Its other steps and pause state are preserved.", "A atividade mudou. Revise o lugar e a observação acima antes de reconectar este fluxo manual. Suas outras etapas e seu estado de pausa serão preservados."],
  acceptFlow: ["Accept current result", "Aceitar resultado atual"],
  useInFlow: ["Use in a flow", "Usar em um fluxo"], manualFlow: ["Manual flow", "Fluxo manual"],
  manualFlowHint: ["This flow uses the same observations without sending notifications. Pause it separately in Flows.", "Este fluxo usa as mesmas observações sem enviar avisos. Para pausá-lo, abra Fluxos."],
  prepareSources: ["Prepare source continuity", "Preparar continuidade entre fontes"], preparationUnavailable: ["The preparation panel is unavailable. Enable its extension to continue.", "O painel de preparação está indisponível. Habilite sua extensão para continuar."],
  title: ["Automatic", "Automático"], description: ["Activities organized by place", "Atividades organizadas por lugar"],
  loading: ["Loading activities…", "Carregando atividades…"], retry: ["Reload", "Recarregar"],
  loadError: ["Could not load Automatic. Reload to try again.", "Não foi possível carregar o Automático. Recarregue para tentar novamente."],
  saveError: ["Could not save. Check your choices and try again.", "Não foi possível salvar. Confira suas escolhas e tente novamente."],
  denied: ["You no longer have permission to manage these activities. Check your access.", "Você perdeu a permissão para gerenciar estas atividades. Confira seu acesso."],
  signIn: ["Your session expired. Sign in again to continue.", "Sua sessão expirou. Entre novamente para continuar."],
  empty: ["Choose a place and review your first activity before activating it.", "Escolha um lugar e revise sua primeira atividade antes de ativar."],
  managedActivities: ["Managed activities", "Atividades gerenciadas"],
  processingServers: ["Open processing servers", "Abrir servidores de processamento"],
  reviewSource: ["Review source and calibration", "Revisar fonte e calibração"],
  noTargets: ["Add a camera or prepare a space to start.", "Adicione uma câmera ou prepare um espaço para começar."],
  enable: ["Activate Automatic", "Ativar Automático"], pause: ["Pause Automatic", "Pausar Automático"],
  pauseActivity: ["Pause activity", "Pausar atividade"], resumeActivity: ["Resume activity", "Retomar atividade"],
  discard: ["Discard the activity draft and leave?", "Descartar o rascunho da atividade e sair?"],
  pauseHint: ["Manual flows and video keep their own controls.", "Fluxos manuais e vídeo mantêm seus próprios controles."],
  add: ["Add activity", "Adicionar atividade"], edit: ["Edit activity", "Editar atividade"],
  choosePlace: ["Choose a place", "Escolha um lugar"],
  guidedTitle: ["Notify me when someone appears in {place}", "Avisar quando uma pessoa aparecer na área {place}"],
  observing: ["Observing", "Observando"],
  notice: ["Show in Toposync notifications", "Mostrar nas notificações do Toposync"],
  desktopEnabled: ["Toposync will also ask this computer to show the notification.", "O Toposync também pedirá ao computador para mostrar o aviso."],
  desktopFiltered: ["Your settings keep this notification inside Toposync.", "Pelas suas configurações, este aviso aparece só no Toposync."],
  highPriority: ["High priority", "Prioridade alta"],
  mediumPriority: ["Medium priority", "Prioridade média"],
  lowPriority: ["Low priority", "Prioridade baixa"],
  localOnly: ["Toposync saves the notification. Nothing is sent to your phone.", "O Toposync guarda o aviso. Nenhum aviso será enviado ao celular."],
  onlyRecord: ["This activity will be recorded without appearing in notifications.", "Esta atividade será registrada sem aparecer nas notificações."],
  simulated: ["Simulates delivery for diagnostics. No external message will be sent.", "Simula a entrega para diagnóstico. Nenhuma mensagem será enviada."],
  photos: ["Choose whether to save images with the notification", "Escolha se deseja guardar imagens do aviso"],
  savePhotos: ["Save images with this notification", "Guardar imagens deste aviso"],
  photoChoice: ["Choose an option. If you save images, crops stay on this computer for up to {duration}.", "Escolha uma opção. Se guardar imagens, os recortes ficarão neste computador por até {duration}."],
  textOnly: ["Text only", "Receber apenas texto"],
  noPhotos: ["The notification will contain text only.", "O aviso terá apenas texto."],
  noImages: ["No images will be saved.", "Nenhuma imagem será guardada."],
  retention: ["Save cropped images on this computer for up to {duration}.", "Guardar recortes neste computador por até {duration}."],
  eventRetention: ["The event text is stored for up to {duration}.", "O texto do evento fica guardado por até {duration}."],
  invalidRetention: ["Check how long the records should be kept.", "Confira por quanto tempo os registros devem ficar guardados."],
  scopeHint: ["The whole camera image is analyzed. Only people in the marked area trigger this notification.", "A câmera analisa a imagem inteira. Só pessoas na área marcada geram este aviso."],
  framing: ["Keep the area in view. Even with a panorama, the camera only monitors its current view.", "Mantenha a área à vista. Mesmo com uma panorâmica, a câmera só observa o enquadramento atual."],
  continuous: ["The camera image is analyzed continuously while the activity is on, without a motion trigger.", "Enquanto a atividade estiver ligada, a imagem será analisada continuamente, sem depender de um sinal de movimento."],
  advanced: ["Advanced options", "Opções avançadas"],
  reviewTitle: ["Review before starting", "Confira antes de começar"],
  startActivity: ["Save and start observing", "Salvar e começar a observar"],
  saveLater: ["Save for later", "Salvar para depois"],
  savedPaused: ["Saved and paused", "Salva e pausada"],
  globallyPaused: ["Automatic is paused", "Automático pausado"],
  resumeOne: ["Starting also resumes this activity", "Ao começar, esta atividade também será retomada"],
  allowResumeOne: ["I want to resume the activity listed above", "Quero retomar a atividade listada acima"],
  resumeOthers: ["Starting also resumes these activities", "Ao começar, estas atividades também serão retomadas"],
  allowResume: ["I want to resume the activities listed above", "Quero retomar as atividades listadas acima"],
  laterHint: ["Saving for later leaves this activity paused.", "Ao salvar para depois, esta atividade ficará pausada."],
  ready: ["Available to start", "Disponível para iniciar"],
  needsAttention: ["Needs attention", "Precisa de atenção"],
  waitingForDetection: ["Waiting for a detection", "Aguardando detecção"],
  waitingForVideo: ["Waiting for a camera image", "Aguardando imagem da câmera"],
  cancelStart: ["Cancel start request", "Cancelar pedido de início"],
  pauseResult: ["Pausing stops new observations from this activity. Saved events keep their original expiry.", "Pausar interrompe novas observações desta atividade. Os registros já salvos mantêm o prazo original."],
  cameraChanged: ["Check the area and camera again. The confirmed view is no longer available.", "Confira a área e a câmera novamente. A imagem escolhida deixou de estar disponível."],
  conflict: ["The settings changed. Your edits are here. Review them again before saving.", "A configuração mudou. Mantivemos suas escolhas. Revise novamente antes de salvar."],
  verifySave: ["We could not confirm the save. Reload before trying again.", "Não foi possível confirmar se a atividade foi salva. Consulte novamente antes de tentar outra vez."],
  previewError: ["Could not verify this activity. Check your choices and try again.", "Não foi possível verificar a atividade. Confira as escolhas e tente novamente."],
  activationError: ["Review this activity again to check the detector and video source.", "Revise a atividade novamente para verificar a detecção e a imagem da câmera."],
  videoConnection: ["Check the video connection in camera settings.", "Confira a conexão de vídeo nas configurações da câmera."],
  noSources: ["Check the camera and the area on the floor plan.", "Confira a câmera e a área na planta."],
  noAccess: ["Check the analysis permissions for this camera.", "Confira as permissões de análise desta câmera."],
  invalidTime: ["Check the selected days, times and time zone.", "Confira os dias, os horários e o fuso horário selecionados."],
  needArea: ["Choose a mapped area on the floor plan.", "Escolha uma área mapeada na planta."],
  checkCameras: ["Check how the selected cameras work together.", "Confira as configurações que ligam as câmeras selecionadas."],
  checkEvents: ["Review the selected camera events or use continuous observation.", "Confira os eventos selecionados na câmera ou use a observação contínua."],
  incompatibleCategories: ["Remove unsupported categories or change the observation.", "Remova as categorias incompatíveis ou altere a observação."],
  removeCategory: ["Remove {category}", "Remover {category}"],
  checkCategory: ["Choose a supported category for this activity.", "Escolha uma categoria compatível com a atividade."],
  needProfile: ["Choose a profile and enter a question.", "Escolha um perfil e digite uma pergunta."],
  diagnosticCode: ["Diagnostic code", "Código de diagnóstico"],
  yes: ["Yes", "Sim"], no: ["No", "Não"],
  unavailableChoice: ["No observation is available for this place. Check your extensions.", "Não há observação disponível para esse lugar. Confira as extensões instaladas."],
  manualOptions: ["Manual flows", "Fluxos manuais"],
  shown: ["This notification is already set up. You can edit it or check its status below.", "Este aviso já foi configurado. Confira o estado ou edite a atividade abaixo."],
  where: ["Where", "Onde"], what: ["What", "O quê"], when: ["When", "Quando"], action: ["What to do", "O que fazer"],
  name: ["Activity name", "Nome da atividade"], sources: ["Participating cameras", "Câmeras participantes"],
  whole: ["Entire camera view", "Imagem inteira da câmera"], area: ["Physical area", "Área física"], region: ["Image region", "Região da imagem"],
  coverage: ["Check that the selected cameras currently show this area.", "Confira se as câmeras selecionadas mostram a área neste momento."],
  always: ["Whenever the activity is on", "Sempre que a atividade estiver ligada"], schedule: ["At selected times", "Em horários selecionados"],
  start: ["From", "Das"], end: ["Until", "Até"], timezone: ["Timezone", "Fuso horário"],
  weekdays: ["Days", "Dias"], mon: ["Monday", "Segunda-feira"], tue: ["Tuesday", "Terça-feira"], wed: ["Wednesday", "Quarta-feira"], thu: ["Thursday", "Quinta-feira"], fri: ["Friday", "Sexta-feira"], sat: ["Saturday", "Sábado"], sun: ["Sunday", "Domingo"],
  review: ["Review activity", "Revisar atividade"], confirm: ["Save reviewed configuration", "Salvar configuração revisada"],
  cancel: ["Cancel", "Cancelar"], back: ["Back to editor", "Voltar ao editor"], busy: ["Preparing…", "Preparando…"],
  requested: ["Requested", "Solicitado"], effective: ["Effective state", "Estado efetivo"],
  enabled: ["Enabled", "Ativado"], disabled: ["Paused", "Pausado"],
  active: ["Observation received", "Observação recebida"], waiting: ["Waiting for an observation", "Aguardando observação"],
  paused: ["Paused", "Pausado"], blocked: ["Blocked", "Bloqueado"], unavailable: ["Unavailable", "Indisponível"],
  diagnosticsUnavailable: ["Unable to check the camera image. The area may still be occupied.", "Não foi possível conferir a imagem da câmera. A área ainda pode estar ocupada."],
  outside_schedule: ["Outside the schedule", "Fora do horário"], preparing: ["Preparing…", "Preparando…"],
  details: ["Preparation details", "Detalhes da preparação"], flows: ["Flows", "Fluxos"],
  providers: ["Some extensions are unavailable. Their activities remain saved.", "Algumas extensões estão indisponíveis. Suas atividades permanecem salvas."],
  invalidProvider: ["An extension returned invalid data.", "Uma extensão enviou dados inválidos."],
  unavailableProvider: ["An extension did not respond.", "Uma extensão não respondeu."],
  retryProviders: ["Check extensions again", "Verificar extensões novamente"],
  checkingProviders: ["Checking extensions…", "Verificando extensões…"],
  providersStillUnavailable: ["Some extensions are still unavailable. Their activities remain saved.", "Algumas extensões continuam indisponíveis. Suas atividades permanecem salvas."],
  providersRecovered: ["Extensions are available again.", "As extensões estão disponíveis novamente."],
  providerCheckFailed: ["Could not check extensions. Try again.", "Não foi possível verificar as extensões. Tente novamente."],
  permissions: ["Specific choices for this activity", "Escolhas específicas desta atividade"],
  recognition: ["Allow identity recognition here", "Permitir reconhecimento de identidade aqui"],
  external: ["Allow this destination to receive the activity data", "Permitir que este destino receba os dados da atividade"],
  audio: ["Allow audio analysis here", "Permitir análise de áudio aqui"],
  actuation: ["Allow the selected physical action", "Permitir a ação física selecionada"],
  tracking: ["Allow tracking here", "Permitir acompanhamento aqui"],
  privacy: ["Analysis permissions by camera", "Permissões de análise por câmera"],
  block: ["Block analysis", "Bloquear análise"], unblock: ["Allow analysis", "Permitir análise"],
  blockHint: ["Blocking also revokes affected manual analysis uses. Video stays independent.", "O bloqueio também revoga usos manuais de análise abrangidos. O vídeo permanece independente."],
  customizations: ["Saved refinements", "Refinamentos salvos"],
  unavailableHint: ["This activity needs preparation. You can save it for later.", "A atividade ainda precisa de preparo. Você pode salvá-la para depois."],
} as const satisfies Record<string, readonly [string, string]>;
export type AutomaticMessage = keyof typeof messages;
export function automaticText(locale: string, key: AutomaticMessage, values: Record<string, string> = {}) {
  const pair = Object.hasOwn(messages, key) ? messages[key] : messages.unavailable;
  return pair[locale === "pt-BR" ? 1 : 0].replace(/\{(\w+)\}/g, (_, token) => values[token] ?? "—");
}

export function automaticRetention(locale: string, key: "photoChoice" | "retention" | "eventRetention", hours: number) {
  if (!Number.isFinite(hours) || hours <= 0) return automaticText(locale, "invalidRetention");
  const duration = new Intl.NumberFormat(locale, { style: "unit", unit: "hour", unitDisplay: "long" }).format(hours);
  return automaticText(locale, key, { duration });
}

export function automaticSchedule(locale: string, schedule?: {
  enabled?: boolean; weekdays?: string[]; start_time?: string; end_time?: string; timezone?: string;
} | null) {
  if (!schedule || schedule.enabled === false) return automaticText(locale, "always");
  const { weekdays, start_time, end_time, timezone } = schedule;
  const days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const clock = /^([01]\d|2[0-3]):[0-5]\d$/;
  if (!Array.isArray(weekdays) || !weekdays.length || !weekdays.every(day => days.includes(day))
    || !start_time || !end_time || !clock.test(start_time) || !clock.test(end_time) || !timezone) {
    return automaticText(locale, "invalidTime");
  }
  // The schedule is a local wall-clock time. Do not convert it to the browser's time zone.
  const time = new Intl.DateTimeFormat(locale, { hour: "numeric", minute: "2-digit", timeZone: "UTC" });
  const localTime = (value: string) => time.format(new Date("2000-01-01T" + value + ":00Z"));
  const dayNames = weekdays.map(day => automaticText(locale, day as AutomaticMessage));
  return [new Intl.ListFormat(locale).format(dayNames), localTime(start_time) + " – " + localTime(end_time), timezone].join(" · ");
}

export function automaticIssueMessage(reason?: string | null, state?: string): AutomaticMessage {
  if (reason?.startsWith("vision_model_")) return "detector";
  switch (reason) {
    case "camera_disabled": return "disabledCamera";
    case "camera_excluded": return "excluded";
    case "resource_capacity": return "capacity";
    case "owner_review_required": return "ownerReview";
    case "observation_pending": return "waitingForDetection";
    case "source_preparation_changed": return "sourcePreparationChanged";
    case "source_ingest_unavailable": case "camera_ingest_disabled": case "streaming_engine_disabled": return "videoConnection";
    case "source_unavailable": case "area_unavailable": return "noSources";
    case "privacy_policy": case "privacy_or_extension": return "noAccess";
    case "schedule_invalid": return "invalidTime";
    case "extension_unavailable": return "preparationUnavailable";
    case "spatial_scope_required": case "metric_area_required": return "needArea";
    case "category_not_supported": return "checkCategory";
    case "ai_question_and_profile_required": return "needProfile";
    case "multiple_sources_required": case "anonymous_continuity_required": return "checkCameras";
    default:
      if (reason?.startsWith("association_")) return "checkCameras";
      if (reason?.startsWith("native_")) return "checkEvents";
      return state === "blocked" ? "blocked" : "activationError";
  }
}
