import type { InjectionKey } from 'vue'

// Node details can be opened from the dashboard, node list or a task.
export interface NodeEditor {
  hasChanges: () => boolean
  requestLeave: (proceed: () => void) => void
}
export const nodeEditorKey: InjectionKey<{ current?: NodeEditor }> = Symbol('nodeEditor')
