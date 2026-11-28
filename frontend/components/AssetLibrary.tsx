"use client";
import { useEffect, useState } from 'react';
import { storageApi, moduleCatalog, pauseModuleInstall, cancelModuleInstall, resumeModuleInstall } from '@/lib/api';
import { type InstallJob, watchInstallLog } from '@/lib/install-progress';
import InstallJobCard from './InstallJobCard';
import { useI18n } from '@/lib/i18n';

type Asset = {id: string; name: string; workspace?: string; current: string;
  origin: string; revisions: string[]; version?: string; source_asset?: string; validation: {runtime: string}};
type CatalogAsset = {id: string; version: string; name: string; license: string; archive: {bytes: number}};
type AssetJob = InstallJob & {kind?: string};

export default function AssetLibrary() {
  const { t } = useI18n();
  const [assets, setAssets] = useState<Asset[]>([]);
  const [archived, setArchived] = useState<Asset[]>([]);
  const [catalog, setCatalog] = useState<CatalogAsset[]>([]);
  const [jobs, setJobs] = useState<AssetJob[]>([]);
  const [source, setSource] = useState('');
  const [destination, setDestination] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const refresh = () => storageApi('assets').then(v => { setAssets(v.assets); setArchived(v.archived || []); });
  useEffect(() => {
    storageApi('asset-catalog').then(v => setCatalog(v.assets)).catch(e => setError(e.message));
    return watchInstallLog(() => Promise.all([storageApi('assets'), moduleCatalog()]),
      ([library, downloads]) => {
        setAssets(library.assets);
        setArchived(library.archived || []);
        setJobs(downloads.jobs.filter((job: AssetJob) => job.kind === 'asset'));
      }, e => setError((e as Error).message), 1000);
  }, []);
  async function control(action: () => Promise<unknown>) {
    setBusy(true); setError('');
    try { await action(); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  async function perform(path: string, body: Record<string, unknown>) {
    setBusy(true); setError(''); setMessage('');
    try {
      const result = await storageApi(path, body);
      setMessage(path.endsWith('/remove') ? t('Asset archived. Saved versions and edits are kept.') : path.endsWith('/restore') ? t('Asset restored.') : result.path || (result.runtime === 'passed'
        ? t('Simulation load check passed. Rendering and task performance have not been checked.')
        : t('Asset files checked. Runtime and task validation are separate.')));
      await refresh();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <section className="space-y-6">
    <div className="world-specs-card space-y-4">
      <div className="space-y-1">
        <h2 className="section-title">{t('Saved assets')}</h2>
        <p className="muted text-xs">{t('Personal copies keep your changes separate from official updates. Save a revision after editing its files.')}</p>
      </div>
      {error && <p role="alert" className="error-text text-xs">{error}</p>}
      {message && <p role="status" className="break-all text-xs state-text-live">{message}</p>}
      {!assets.length && <p className="muted text-xs">{t('No local assets yet.')}</p>}
      {assets.map(asset => <article key={asset.id} className="world-instance-card space-y-3">
        <h3 className="text-sm font-semibold">{asset.name}</h3>
        <p className="muted text-xs">{t('Saved revisions')}: {asset.revisions.length}</p>
        <details className="text-xs"><summary className="cursor-pointer">{t('Files and revision')}</summary>
          <p className="break-all text-xs mt-1">{asset.workspace}</p>
          <code className="break-all text-[11px] text-neutral-400">{asset.current}</code>
        </details>
        <p className="muted text-xs">{t('Asset files checked. Runtime and task validation are separate.')}</p>
        <div className="flex flex-wrap gap-2">
          <button type="button" className="nerv-control action action-xs" disabled={busy} onClick={() => perform(`assets/${asset.id}/clone`, {})}>{t('Create personal copy')}</button>
          {asset.origin !== 'official' && <button type="button" className="nerv-control action action-xs" disabled={busy} onClick={() => perform(`assets/${asset.id}/save`, {})}>{t('Check and save revision')}</button>}
          <button type="button" className="nerv-control action action-xs" disabled={busy} onClick={() => perform(`assets/${asset.id}/verify`, {})}>{t('Check')}</button>
          <button type="button" className="nerv-control action action-xs" disabled={busy} onClick={() => perform(`assets/${asset.id}/check`, {revision: asset.current})}>{t('Check simulation loading')}</button>
        </div>
        <p className="muted text-xs">{t('Compatible saved scenes appear in New Session. A running session keeps its original revision.')}</p>
        <details className="text-xs"><summary className="cursor-pointer">{t('Export asset package')}</summary>
          <div className="space-y-2 pt-2 max-w-xl">
            <label className="form-label">{t('New ZIP file path')}<input className="nerv-input" value={destination} onChange={e => setDestination(e.target.value)} /></label>
            <button type="button" className="nerv-control action action-xs" disabled={busy || !destination.trim()} onClick={() => perform(`assets/${asset.id}/export`, {destination})}>{t('Export asset package')}</button>
          </div>
        </details>
        <button type="button" className="text-link text-xs" disabled={busy} onClick={() => perform(`assets/${asset.id}/remove`, {})}>{t('Archive asset')}</button>
      </article>)}
      {archived.length > 0 && <details className="text-xs"><summary className="cursor-pointer">{t('Archived assets')}</summary>
        <p className="muted mt-1">{t('Archived assets are hidden from new sessions. Saved versions, active sessions and personal edits are preserved; archiving does not free disk space.')}</p>
        {archived.map(asset => <div className="flex items-center justify-between gap-3 py-2" key={asset.id}>
          <span>{asset.name}</span><button type="button" className="text-link" disabled={busy} onClick={() => perform(`assets/${asset.id}/restore`, {})}>{t('Restore asset')}</button>
        </div>)}
      </details>}
    </div>

    {jobs.map(job => <InstallJobCard key={job.id} job={job} label={job.module} retryDisabled={busy}
      onPause={() => control(() => pauseModuleInstall(job.id))}
      onCancel={() => control(() => cancelModuleInstall(job.id))}
      onRetry={() => control(() => resumeModuleInstall(job.id))}/>) }

    <div className="world-specs-card space-y-4">
      <h2 className="section-title">{t('Official assets')}</h2>
      {!catalog.length && <p className="muted text-xs">{t('This release has no published asset packages.')}</p>}
      <div className="grid gap-3 md:grid-cols-2">
        {catalog.map(entry => {
          const installed = assets.some(asset => asset.origin === 'official' && asset.source_asset === entry.id && asset.version === entry.version);
          return <article key={`${entry.id}:${entry.version}`} className="world-instance-card space-y-3">
            <h3 className="text-sm font-semibold">{entry.name}</h3>
            <p className="muted text-xs">{entry.version} · {entry.license} · {(entry.archive.bytes / 1024 / 1024).toFixed(1)} MB</p>
            <button type="button" className="nerv-control action action-sm" disabled={busy || installed || jobs.some(job => ['queued', 'running'].includes(job.state))}
              onClick={() => control(() => storageApi('asset-catalog/install', {id: entry.id, version: entry.version}))}>
              {installed ? t('Installed') : t('Install asset')}
            </button>
          </article>;
        })}
      </div>
    </div>

    <div className="world-specs-card">
      <details open={!assets.length}>
        <summary className="cursor-pointer text-sm font-medium">{t('Import local asset')}</summary>
        <div className="space-y-3 pt-3 max-w-2xl">
          <p className="muted text-xs">{t('Choose a directory or ZIP containing nerv-asset.json and its MuJoCo files. The original stays unchanged.')}</p>
          <label className="form-label">{t('Asset directory or ZIP path')}<input className="nerv-input" value={source} onChange={e => setSource(e.target.value)} /></label>
          <button type="button" className="nerv-control action action-sm" disabled={busy || !source.trim()} onClick={() => perform('assets/import', {source})}>{busy ? t('Working…') : t('Import local asset')}</button>
        </div>
      </details>
    </div>
  </section>;
}
