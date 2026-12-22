import {
  readTaskCatalog, readPalmModels, PalmModelControls, canRepairPoseArtifact, installPoseArtifact,
} from "./VisionModelCatalog";
import { isVisionModelPreparationActive, resolveVisionCatalogSelection } from "./visionCatalogSelection";
import {
  getProcessingServerStatus,
  installProcessingServerVisionModel,
  uploadProcessingServerVisionModelArtifact,
} from "../../../../../util/api";
import { CustomOnnxWizardModal } from "../../../../CustomOnnxWizardModal";
import { HuggingFaceImportModal } from "../../../../HuggingFaceImportModal";
import { VisionPreparationProgress } from "../../../../VisionPreparationProgress";
import { LocalBuildConsentModal } from "../../../../LocalBuildConsentModal";
import { Modal } from "../../../../Modal";

// Reuse the processing server and topology controls without bundling a second
// catalog client or a second modal stack in a remote module.
export const processingControls = {
  getProcessingServerStatus, installProcessingServerVisionModel, uploadProcessingServerVisionModelArtifact,
  CustomOnnxWizardModal, HuggingFaceImportModal, LocalBuildConsentModal, Modal, VisionPreparationProgress,
  readTaskCatalog, readPalmModels, PalmModelControls, canRepairPoseArtifact, installPoseArtifact,
  isVisionModelPreparationActive, resolveVisionCatalogSelection,
};
