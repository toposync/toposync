import { lazyView } from "../../shared/lazyView";
import { i18n } from "../util/i18n";

export const viewText = (key: string, fallback: string) => i18n.t(key, {}, fallback);
export const StreamsDashboard = lazyView(() => import("./streams/StreamsDashboard").then(module => module.StreamsDashboard), viewText);
