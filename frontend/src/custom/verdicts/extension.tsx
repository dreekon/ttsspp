import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconReview } from '@/components/BrandIcons'

export const Verdicts = lazy(() => import('./Page').then(m => ({ default: m.Verdicts })))

const extension: FrontendExtension = {
  id: 'official.verdicts',
  apiVersion: 1,
  routes: [
    { id: 'verdicts', path: '/verdicts', component: Verdicts },
  ],
  navigation: [
    { id: 'verdicts', routeId: 'verdicts', label: '判据账本', icon: IconReview },
  ],
}

export default extension
