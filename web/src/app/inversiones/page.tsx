import Sidebar from '@/components/Sidebar'
import SeccionTabs from '@/components/SeccionTabs'
import ActualizarInversiones from '@/components/ActualizarInversiones'
import InversionesView from '@/components/InversionesView'
import { getInversiones } from '@/lib/queries'
import { hoyISO } from '@/lib/fechas'

export const dynamic = 'force-dynamic'

export default async function InversionesPage() {
  const { pedido, ...inversiones } = await getInversiones()

  return (
    <div className="flex min-h-screen">
      <Sidebar />

      <main className="flex-1 px-4 md:px-8 pt-6 pb-safe-24 md:py-8 md:pb-8 overflow-auto">
        <div className="max-w-3xl mx-auto">
          <SeccionTabs />
          <div className="mb-6 flex items-start justify-between gap-4">
            <div>
              <h1 className="text-2xl font-semibold tracking-tight text-foreground">Inversiones</h1>
              <p className="text-muted-foreground text-sm mt-1">Tu cartera en Balanz</p>
            </div>
            <ActualizarInversiones pedido={pedido} />
          </div>

          <InversionesView {...inversiones} hoy={hoyISO()} />
        </div>
      </main>
    </div>
  )
}
