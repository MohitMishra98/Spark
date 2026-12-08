import { useEffect, useState } from 'react';
import { SparkCanvas } from './components/SparkCanvas';
import { Navbar } from './components/Navbar';
import { Hero } from './components/Hero';
import { CoreBenefits } from './components/CoreBenefits';
import { DayTimeline } from './components/DayTimeline';
import { ToolDock } from './components/ToolDock';
import { UseCases } from './components/UseCases';
import { Pricing } from './components/Pricing';
import { Faq } from './components/Faq';
import { Footer } from './components/Footer';
import { AccessModal } from './components/AccessModal';
import { SparkWorkspace } from './components/workspace/SparkWorkspace';

type AppView = 'landing' | 'workspace';

function resolveInitialView(): AppView {
  if (typeof window === 'undefined') return 'landing';
  const { pathname, hash } = window.location;
  if (pathname.startsWith('/workspace') || hash.startsWith('#/workspace')) {
    return 'workspace';
  }
  return 'landing';
}

export default function App() {
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [view, setView] = useState<AppView>(resolveInitialView);

  useEffect(() => {
    const syncFromLocation = () => {
      setView(resolveInitialView());
    };
    window.addEventListener('popstate', syncFromLocation);
    window.addEventListener('hashchange', syncFromLocation);
    return () => {
      window.removeEventListener('popstate', syncFromLocation);
      window.removeEventListener('hashchange', syncFromLocation);
    };
  }, []);

  const navigateTo = (nextView: AppView) => {
    setView(nextView);
    if (typeof window !== 'undefined') {
      const targetPath = nextView === 'workspace' ? '/workspace' : '/';
      if (window.location.pathname !== targetPath) {
        window.history.pushState({}, '', targetPath);
      }
    }
  };

  if (view === 'workspace') {
    return <SparkWorkspace onBackToLanding={() => navigateTo('landing')} />;
  }

  return (
    <div className="min-h-screen bg-[#07090e] text-[#e5e9f0] selection:bg-blue-600/30 selection:text-white relative">
      <SparkCanvas />
      <div className="relative z-10">
        <Navbar
          onOpenAccess={() => setIsModalOpen(true)}
          onOpenWorkspace={() => navigateTo('workspace')}
        />
        <main>
          <Hero onOpenAccess={() => setIsModalOpen(true)} />
          <CoreBenefits />
          <DayTimeline />
          <ToolDock />
          <UseCases />
          <Pricing onOpenAccess={() => setIsModalOpen(true)} />
          <Faq />
        </main>
        <Footer />
        <AccessModal isOpen={isModalOpen} onClose={() => setIsModalOpen(false)} />
      </div>
    </div>
  );
}
