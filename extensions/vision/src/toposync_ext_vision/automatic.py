"""Discoverable vision behaviors backed by the camera planner and existing operators."""

from toposync_ext_cameras.observation_categories import DEFAULT_OBSERVATION_MODEL_ID

from .identity.pipelines import RecognizeIdentityConfig
from .pipelines.schemas import VisionPoseEstimateConfig, VisionSegmentInstancesConfig
from .registry.manifests import build_default_model_registry
from .registry.recommendations import detector_categories


_CATEGORY_TITLES = {
    "person": ("People", "Pessoas"),
    "car": ("Cars", "Carros"),
    "truck": ("Trucks", "Caminhões"),
    "bus": ("Buses", "Ônibus"),
    "motorcycle": ("Motorcycles", "Motocicletas"),
    "dog": ("Dogs", "Cães"),
    "cat": ("Cats", "Gatos"),
    "bicycle": ("Bicycles", "Bicicletas"),
}
_LEGACY_CATEGORIES = ("person", "car", "truck", "bus", "motorcycle", "dog", "cat")


def _detector_labels(registry, model_id: str) -> list[str] | None:
    requested = model_id.strip().lower()
    model = next((item for item in registry.list_manifests(task="detection")
                  if item.model_id == requested), None)
    return detector_categories(model) if model else None


def _category_choice(label: str) -> dict:
    english, portuguese = _CATEGORY_TITLES.get(label, (label, label))
    return {"value": label, "title": {"en": english, "pt-BR": portuguese}}


async def _analyze_images(*, dependencies, images, model_id, category, confidence_threshold):
    """Run the configured detector on a short, isolated sequence with no event outputs."""
    import asyncio
    import logging
    from dataclasses import replace

    from toposync.runtime.pipelines.execution import NodeExecutionContext, NodeRuntimeMetrics
    from toposync.runtime.pipelines.execution_scheduler import ExecutionScheduler
    from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet

    from .processing.tasks.detection import VisionDetectRuntime

    if not model_id or not category or not 1 <= len(images) <= 2:
        raise ValueError("Expected a detector, category and one or two images")
    # Keep the model registry, backend factory and scheduler. No image, detection
    # or packet is published to the normal pipeline, inspection or its observers.
    runtime = VisionDetectRuntime(
        {"model_id": model_id, "categories": [category], "confidence_threshold": confidence_threshold,
         "emit_mode": "annotate", "max_objects_per_frame": 512},
        replace(dependencies, services=None),
    )
    scheduler = dependencies.execution_scheduler or ExecutionScheduler()
    context = NodeExecutionContext(
        node_id="detect", operator_id="vision.detect", execution_mode="thread_pool",
        max_concurrency=1, scheduler=scheduler, pipeline_name="vision.detector.analyze_images",
        inputs={}, outputs={}, cancel_event=asyncio.Event(), metrics=NodeRuntimeMetrics(),
        logger=logging.getLogger(__name__),
    )
    results = []
    try:
        await runtime.prepare(context)
        for image in images:
            packet = Packet.create(stream_id="image", lifecycle=Lifecycle.OPEN,
                                   artifacts={"main": Artifact("main", image, mime_type="image/raw")})
            annotated, = await runtime.process_packet(packet, context)
            vision = annotated.payload["vision"]
            if (vision["model_id"] != model_id.strip().lower()
                    or any(item["model_id"] != vision["model_id"] for item in vision["detections"])):
                raise ValueError("Detection model changed during private analysis")
            results.append(vision["detections"])
        return results
    finally:
        await runtime.shutdown()
        if dependencies.execution_scheduler is None:
            await scheduler.shutdown()


def register_automatic_capabilities(services):
    import asyncio
    import time
    from .pipelines.operators import _vision_model_diagnostics

    check_detector = _vision_model_diagnostics("detection")
    detector_cache = {}

    async def detector_blocker(*, model_id):
        cached = detector_cache.get(model_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        diagnostics = await asyncio.to_thread(check_detector, {"model_id": model_id}, {})
        reason = next((item.code for item in diagnostics if item.severity == "error"), None)
        detector_cache[model_id] = (time.monotonic() + 3, reason)
        return reason

    async def categories(*, model_id):
        return _detector_labels(await asyncio.to_thread(build_default_model_registry), model_id)

    services.register("vision.detector.config_blocker", detector_blocker)
    services.register("vision.detector.categories", categories)
    services.register("vision.detector.analyze_images", _analyze_images)

    def catalog():
        entries = []
        models = build_default_model_registry()
        visit_labels = _detector_labels(models, DEFAULT_OBSERVATION_MODEL_ID) or []
        for name, en, pt, extra, scopes in [
            ("presence", "Presence", "Presença", [], ["camera", "image_region", "physical_area"]),
            ("entry", "Observed entry", "Entrada observada", [], ["image_region", "physical_area"]),
            (
                "dwell",
                "Remaining in a place",
                "Permanência",
                [],
                ["camera", "image_region", "physical_area"],
            ),
            (
                "stationary",
                "Stopped person or vehicle",
                "Pessoa ou veículo parado",
                ["camera.velocity_estimation", "core.stationary_event"],
                ["physical_area"],
            ),
            (
                "route",
                "Multicamera route",
                "Percurso entre câmeras",
                ["vision.associate_entities", "vision.entity_activity"],
                ["physical_area"],
            ),
            (
                "recognition",
                "Recognize a person or pet",
                "Reconhecer pessoa ou animal",
                [
                    "vision.identity_context",
                    "vision.identity_evidence",
                    "vision.recognize_identity",
                ],
                ["camera", "image_region", "physical_area"],
            ),
            (
                "pose",
                "Pose details",
                "Detalhes da postura",
                ["vision.pose_estimate"],
                ["camera", "image_region", "physical_area"],
            ),
            (
                "gestures",
                "Observed gestures",
                "Gestos observados",
                ["vision.pose_estimate", "vision.gesture_recognize"],
                ["camera", "image_region", "physical_area"],
            ),
            (
                "segmentation",
                "Object silhouettes",
                "Contornos dos objetos",
                ["vision.segment_instances"],
                ["camera", "image_region", "physical_area"],
            ),
        ]:
            labels = visit_labels if name in {"presence", "entry", "dwell"} else _LEGACY_CATEGORIES
            entry = {
                "id": "vision." + name,
                "kind": "observation",
                "extension_id": "com.toposync.vision",
                "title": {"en": en, "pt-BR": pt},
                "scopes": scopes,
                "operators": ["camera.source", "vision.detect", "vision.track", *extra],
                "planner": "automatic.plan.camera_observation",
                "preparation_validator": "automatic.validate.camera_observation",
                "required_features": ["tracking"],
                "required_consents": ["recognition"] if name == "recognition" else [],
                "advanced": name in {"pose", "gestures", "segmentation"},
                "diagnostics_provider": "automatic.diagnostics.camera_observation",
                "configuration_panels": [
                    {"operator": "camera.onvif_state_gate", "field": "native_observation", "minimum_sources": 1,
                     "title": {"en": "Observation and camera events", "pt-BR": "Observação e eventos da câmera"}},
                    {
                        "operator": "vision.associate_entities",
                        "field": "association",
                        "minimum_sources": 2,
                    }
                ],
                "fields": [
                    {
                        "name": "categories",
                        "type": "multiple",
                        "title": {"en": "Observe", "pt-BR": "Observar"},
                        "default": ["person"] if "person" in labels else [],
                        "choices": [_category_choice(label) for label in labels],
                    },
                    {
                        "name": "minimum_duration_seconds",
                        "type": "number",
                        "default": 1,
                        "minimum": 0,
                        "maximum": 3600,
                        "title": {
                            "en": "Observed duration (seconds)",
                            "pt-BR": "Duração observada (segundos)",
                        },
                    },
                    *(
                        [
                            {
                                "name": "max_speed_mps",
                                "type": "number",
                                "default": 1 / 3.6,
                                "minimum": 0,
                                "maximum": 100,
                                "title": {
                                    "en": "Maximum stopped speed (metres/second)",
                                    "pt-BR": "Velocidade máxima de parada (metros/segundo)",
                                },
                            }
                        ]
                        if name == "stationary"
                        else []
                    ),
                ],
            }
            schema = {
                "recognition": RecognizeIdentityConfig,
                "pose": VisionPoseEstimateConfig,
                "gestures": VisionPoseEstimateConfig,
                "segmentation": VisionSegmentInstancesConfig,
            }.get(name)
            if schema:
                entry["resource_parameters_schema"] = schema.model_json_schema()
            eligible = {"pose": {"person"}, "gestures": {"person"}, "recognition": {"person", "dog", "cat"}}.get(name)
            if eligible:
                entry["fields"][0]["choices"] = [choice for choice in entry["fields"][0]["choices"] if choice["value"] in eligible]
            if name == "recognition":
                entry["resource_operator"] = "vision.recognize_identity"
                entry["resource_consent_fields"] = ["policies"]
                entry["resource_hint"] = {
                    "en": "Use measured calibration values for the selected model. Without a calibrated policy, identity remains unconfirmed. Manage gallery references in People and pets; prepare models in the identity evidence operator in Flows.",
                    "pt-BR": "Use valores de calibração medidos para o modelo selecionado. Sem política calibrada, a identidade permanece não confirmada. Gerencie referências da galeria em Pessoas e pets; prepare modelos no operador de evidência de identidade em Fluxos.",
                }
            if name in {"pose", "gestures", "segmentation"}:
                entry["operators"].append("vision.observation_detail")
                task = "segmentation" if name == "segmentation" else "pose"
                limit = "max_instances_per_frame" if task == "segmentation" else "max_poses_per_frame"
                entry["resource_fields"] = [
                    {
                        "name": "model_id", "type": "select", "required": True,
                        "title": {"en": "Local model", "pt-BR": "Modelo local"},
                        "choices": [
                            {"value": model.model_id, "title": {"en": model.display_name or model.model_id}}
                            for model in models.list_manifests(task=task)
                        ],
                    },
                    {
                        "name": limit, "type": "number", "default": 16,
                        "minimum": 1, "maximum": 512, "step": 1,
                        "title": {"en": "Maximum subjects per image", "pt-BR": "Máximo de sujeitos por imagem"},
                    },
                ]
                entry["resource_hint"] = {
                    "en": "Selecting a model does not install it. Activation checks its availability; details do not change the activity duration or destination.",
                    "pt-BR": "Selecionar um modelo não o instala. A ativação verifica sua disponibilidade; o detalhe não altera a duração nem o destino da atividade.",
                }
                if name == "gestures":
                    entry["resource_fields"].append({
                        "name": "estimate_hands", "type": "boolean", "default": False,
                        "title": {"en": "Estimate hands for wave recognition", "pt-BR": "Estimar mãos para reconhecer acenos"},
                    })
                    entry["resource_hint"] = {
                        "en": "Prepare the selected pose model on the processing server. Hand estimation requests 12 frames per second. Also prepare the MediaPipe palm detector and 21-point hand model.",
                        "pt-BR": "Prepare o modelo de pose selecionado no servidor de processamento. A estimativa das mãos solicita 12 quadros por segundo. Para usá-la, prepare também o detector de palmas e o modelo de 21 pontos da mão do MediaPipe.",
                    }
                if name == "segmentation":
                    entry["resource_hint"] = {
                        "en": "Publishes the selected subject's contour locally, without mask images. Selecting a model does not install it.",
                        "pt-BR": "Publica localmente o contorno do sujeito selecionado, sem imagens de máscara. Selecionar um modelo não o instala.",
                    }
            entries.append(entry)
        return entries

    services.register("automatic.catalog.vision", catalog)
