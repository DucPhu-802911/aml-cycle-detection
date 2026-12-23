import { create } from 'zustand'
import { persist } from 'zustand/middleware'

export type AlertStatus = 'new' | 'reviewed' | 'suspicious' | 'dismissed'

type AppState = {
  /** Global detection window (hours between two consecutive steps) */
  windowHours: number
  setWindowHours: (h: number) => void
  /** Reveal synthetic ground-truth labels (evaluation only) */
  showLabels: boolean
  setShowLabels: (v: boolean) => void
  /** Analyst decisions on alerts, kept in the browser (localStorage) */
  alertStatus: Record<string, AlertStatus>
  setAlertStatus: (id: string, s: AlertStatus) => void
  resetAlerts: () => void
}

export const useAppStore = create<AppState>()(
  persist(
    (set) => ({
      windowHours: 24,
      setWindowHours: (h) => set({ windowHours: h }),
      showLabels: true,
      setShowLabels: (v) => set({ showLabels: v }),
      alertStatus: {},
      setAlertStatus: (id, s) =>
        set((st) => {
          const next = { ...st.alertStatus, [id]: s }
          if (s === 'new') delete next[id]
          return { alertStatus: next }
        }),
      resetAlerts: () => set({ alertStatus: {} }),
    }),
    { name: 'aml-cycle-app' }
  )
)
