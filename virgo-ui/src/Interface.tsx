import ReportDatePicker from './ReportDatePicker';
import AnswerContent from './AnswerContent';
import useScrollTilt from './useScrollTilt';
import WorkspaceNavigation, { NavigationIcon } from './WorkspaceNavigation';
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import type { CSSProperties, FormEvent } from 'react';

import type { Conversation, Message } from './chatHistory';

const RESPONSE_FEEDBACK_MS = 400;
const DASHBOARD_REFRESH_MS = 30_000;
const messageTime = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
const mobileLayout = window.matchMedia('(max-width: 650px)');
const isMobileLayout = () => mobileLayout.matches;
function subscribeToMobileLayout(onChange: () => void) {
  mobileLayout.addEventListener('change', onChange);
  return () => mobileLayout.removeEventListener('change', onChange);
}

function useSlowResponse(pending: boolean) {
  const [slow, setSlow] = useState(false);
  useLayoutEffect(() => {
    setSlow(false);
    if (!pending) return;
    const timer = window.setTimeout(() => setSlow(true), RESPONSE_FEEDBACK_MS);
    return () => window.clearTimeout(timer);
  }, [pending]);
  return pending && slow;
}

type MewsCategory = {
  id: string;
  name: string;
  occupied: number | null;
  usable: number | null;
  confirmed: number | null;
  out_of_order: number | null;
  trend: { date: string; occupied: number | null; usable: number | null; out_of_order: number | null; confirmed: number | null }[];
};

type MewsMetrics = {
  report_date: string;
  timezone: string | null;
  movement_trend: { date: string; arrivals: number | null; departures: number | null }[];
  movements: { arrivals: { reservations: number; guests: number | null }; departures: { reservations: number; guests: number | null } } | null;
  availability: { groups: { type: string; categories: MewsCategory[] }[]; category_count: number; expected_category_count: number } | null;
};

type DatasetStatus = { fresh?: boolean; complete?: boolean; reconciled_at?: string; polled_through?: string; error?: string; source?: string };
type DashboardFinance = { totals?: Record<string, string> | null; count?: number; status: DatasetStatus };
type OperationalOccupancy = {
  housekeeping_occupied_rooms?: number | null;
  housekeeping_rooms_reported?: number;
  configured_rooms?: number;
  checked_in_reservations?: number;
  guests_on_checked_in_reservations?: number | null;
  past_checkout_reservations?: number;
  data?: DatasetStatus;
  error?: string;
};
type CloudbedsDashboard = {
  status: DatasetStatus;
  metrics?: Partial<Record<(typeof cloudbedsMetricGroups)[number]['rows'][number][0], number | null>> & {
    roomBlocks?: Record<string, number | null>;
  };
};
type RoomInventory = DatasetStatus & {
  record_count?: number;
  active_rooms_reported?: number;
  configured_physical_rooms?: number | null;
  data?: DatasetStatus;
};
type Dashboard = { retrievalMs?: Partial<Record<string, number>>; occupancyScope?: string; occupancyBasis?: string; operationalOccupancy?: OperationalOccupancy; cloudbedsDashboard?: CloudbedsDashboard; bookingActivity?: { count: number | null; status: DatasetStatus }; roomInventory?: RoomInventory | null; isFuture?: boolean; reportingToday?: string; reportingTimeZone?: string; reservationActivity?: { status?: DatasetStatus; total: number | null; byStatus: Record<string, number>; averageStayNights: number | null }; financial?: Record<string, DashboardFinance>; dataStatus?: Record<string, DatasetStatus>; provider?: string; report_type?: 'daily_reservations'; mews_metrics?: MewsMetrics; kpis: Record<string, number | null>; arrivalsToday: number | null; departuresToday: number | null; activity: Record<string, number | null>; roomBlocks: Record<string, number | null> };

function dashboardSectionStatuses(data: Dashboard) {
  return [
    ['Cloudbeds daily report', data.cloudbedsDashboard?.status],
    ['reservations', data.reservationActivity?.status],
    ['bookings', data.bookingActivity?.status],
    ['room inventory', data.roomInventory?.data ?? data.roomInventory],
    ['occupancy', data.dataStatus?.occupancy],
    ['operational occupancy', data.operationalOccupancy],
    ['revenue', data.financial?.revenue?.status],
    ['payments', data.financial?.payments?.status],
  ] as const;
}

function dashboardPendingSections(data: Dashboard) {
  return dashboardSectionStatuses(data)
    .filter(([, status]) => status?.error === 'cache_warming' || status?.error === 'event_refresh_pending' || status?.error === 'summary_refresh_pending' || status?.error === 'financial_history_warming' || status?.error === 'provider_rate_limited')
    .map(([section]) => section);
}

function refreshStatus(status: DatasetStatus) {
  const asOf = status.polled_through ?? status.reconciled_at;
  if (!asOf) return status.error?.replaceAll('_', ' ') ?? 'Data unavailable';
  const time = new Date(asOf).toLocaleString();
  if (status.source === 'daily_history') return `Archived ${time}`;
  if (status.fresh && status.complete) return `Synced ${time}`;
  const reason = status.error === 'provider_rate_limited' ? 'provider rate limit'
    : status.error && !['cache_warming', 'event_refresh_pending', 'summary_refresh_pending'].includes(status.error)
      ? 'refresh failed, retrying'
      : 'refresh pending';
  return `Saved at ${time} (${reason})`;
}

const pendingListFormat = new Intl.ListFormat('en', { style: 'long', type: 'conjunction' });
const chatHistoryDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
const suggestions = ['Summarize reservations by status this week.', 'Compare arrivals and departures for the selected date.', 'How many physical rooms are configured?', 'Summarize revenue and payments for the selected date.'];
type ChartItem = { label: string; value: number | null | undefined; tone?: string };
const numberFormat = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 });
function displayNumber(value: number | null | undefined) {
  return value == null || !Number.isFinite(value) ? 'Unavailable' : numberFormat.format(value);
}

function RetrievalTime({ milliseconds, chat = false }: { milliseconds?: number; chat?: boolean }) {
  if (milliseconds == null || !Number.isFinite(milliseconds) || milliseconds < 0) return null;
  const elapsed = milliseconds < 1 ? '<1 ms' : milliseconds < 1000
    ? `${Math.round(milliseconds)} ms`
    : `${numberFormat.format(milliseconds / 1000)} s`;
  return <span className="retrieval-time" title={chat ? "Chat request and reply time" : "Backend data retrieval time"}>
    {chat ? "Answered in" : "Retrieved in"} {elapsed}
  </span>;
}

function OperationalOccupancyPanel({ report, retrievalMs }: { report: OperationalOccupancy; retrievalMs?: number }) {
  return <section className="panel">
    <div className="panel-heading"><div><h2>Operational occupancy</h2><p>Today at the property</p></div>
      {report.data && <RetrievalTime milliseconds={retrievalMs}/>}
    </div>
    {report.data ? <>
      <dl className="operational-occupancy">
        <div><dt>Rooms marked occupied by housekeeping</dt><dd>{displayNumber(report.housekeeping_occupied_rooms)}</dd></div>
        <div><dt>Guests on checked-in reservations</dt><dd>{displayNumber(report.guests_on_checked_in_reservations)}</dd></div>
        <div><dt>Checked-in reservations</dt><dd>{displayNumber(report.checked_in_reservations)}</dd></div>
        <div><dt>Still checked in past scheduled checkout</dt><dd>{displayNumber(report.past_checkout_reservations)}</dd></div>
      </dl>
      {report.housekeeping_occupied_rooms == null && <p className="panel-footnote">Housekeeping reported occupancy for {report.housekeeping_rooms_reported} of {report.configured_rooms} configured rooms.</p>}
      {!report.data.fresh && <p className="panel-footnote">Showing the last saved reconciliation. Current room occupancy needs verification.</p>}
    </> : <p className="panel-footnote">{report.error === 'cache_warming' ? 'Waiting for the first occupancy sync.' : 'Operational occupancy is unavailable.'}</p>}
  </section>;
}
function RecordBars({ items, label }: { items: ChartItem[]; label: string }) {
  const maximum = Math.max(1, ...items.map(item => typeof item.value === 'number' && Number.isFinite(item.value) ? Math.max(0, item.value) : 0));
  return <div className="record-bars" role="group" aria-label={label}>
    {items.map(item => <div className={`bar-item${item.tone ? ` bar-${item.tone}` : ''}`} key={item.label}>
      <div className="bar-label"><span>{item.label}</span><strong>{displayNumber(item.value)}</strong></div>
      <div className="bar-rail" aria-hidden="true"><span style={{ width: `${typeof item.value === 'number' && Number.isFinite(item.value) ? Math.max(0, item.value) / maximum * 100 : 0}%` }}/></div>
    </div>)}
  </div>;
}
function OccupancyGauge({ value }: { value: number | null | undefined }) {
  const valid = typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100;
  return <div className="occupancy-gauge">
    <svg viewBox="0 0 160 160" aria-hidden="true"><circle className="gauge-track" cx="80" cy="80" r="64"/><circle className="gauge-value" cx="80" cy="80" r="64" pathLength="100" strokeDasharray={`${valid ? value : 0} 100`} transform="rotate(-90 80 80)"/></svg>
    <div><strong>{valid ? `${displayNumber(value)}%` : 'Unavailable'}</strong><span>Occupancy</span></div>
  </div>;
}
type MetricKind = 'rooms' | 'guests' | 'arrivals' | 'blocked';
const metricPaths: Record<MetricKind, string> = {
  rooms: 'M4 21V4h16v17M2 21h20M9 21v-5h6v5M8 8h2m4 0h2M8 12h2m4 0h2',
  guests: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2m20 0v-2a4 4 0 0 0-3-3.87M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm7-7.87a4 4 0 0 1 0 7.75',
  arrivals: 'M14 3h6v18h-6M3 12h12m-5-5 5 5-5 5',
  blocked: 'M7 10V7a5 5 0 0 1 10 0v3M5 10h14v11H5V10Zm7 5v2',
};
function MetricCard({ label, value, detail, kind, className = '', suffix = '', retrievalMs }: { label: string; value: number | null | undefined; detail: string; kind: MetricKind; className?: string; suffix?: string; retrievalMs?: number }) {
  const unavailable = value == null || !Number.isFinite(value);
  return <article className={`metric-card metric-${kind} ${className}`}>
    <div className="metric-heading"><span className="metric-label">{label}</span>
      <span className="metric-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={metricPaths[kind]}/></svg></span>
    </div>
    <strong className={unavailable ? 'metric-unavailable' : ''}>{displayNumber(value)}{!unavailable && suffix}</strong>
    <small>{detail}</small>
    {!unavailable && <RetrievalTime milliseconds={retrievalMs}/>}
  </article>;
}

function DashboardSkeleton({ provider }: { provider: string }) {
  const showMetrics = provider !== 'Mews';

  return <div className="dashboard-skeleton">
    <span className="sr-only" role="status">Loading the selected report.</span>
    <div aria-hidden="true">
      {showMetrics && <div className="metric-grid">
        {Object.keys(metricPaths).map(kind => <div className="metric-card" key={kind}>
          <div className="metric-heading">
            <span className="skeleton-line dashboard-placeholder-label"/>
            <span className="metric-icon"/>
          </div>
          <span className="skeleton-line dashboard-placeholder-value"/>
          <span className="skeleton-line dashboard-placeholder-label"/>
        </div>)}
      </div>}
      <div className={showMetrics ? 'dashboard-grid' : undefined}>
        <div className="panel dashboard-placeholder-panel">
          <span className="skeleton-line dashboard-placeholder-title"/>
          <div className="record-bars">
            {['first', 'second', 'third'].map(row => <span className="skeleton-line" key={row}/>)}
          </div>
        </div>
        {showMetrics && <div className="panel dashboard-placeholder-panel">
          <span className="skeleton-line dashboard-placeholder-title"/>
          <div className="dashboard-placeholder-ring"/>
        </div>}
      </div>
    </div>
  </div>;
}

const mewsTrendDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });

type MewsChartPoint = { date: string; first: number | null; second: number | null };

function MewsTrend({ points, labels }: { points: MewsChartPoint[]; labels: readonly [string, string] }) {
  if (!points.some(point => point.first !== null || point.second !== null)) {
    return <p className="muted">No data for this period.</p>;
  }
  const max = Math.max(1, ...points.flatMap(point => [point.first ?? 0, point.second ?? 0]));
  return <>
    <div className="mews-trend-legend"><span>{labels[0]}</span><span>{labels[1]}</span></div>
    <ul className="mews-trend">
      {points.map(point => <li key={point.date}>
        <div className="mews-trend-bars">
          {[point.first, point.second].map((value, series) => <div className="mews-trend-slot" key={labels[series]}>
            <span className="sr-only">{labels[series]} {displayNumber(value)}.</span>
            <span aria-hidden="true" className="mews-trend-bar" data-missing={value === null}
              style={{ height: value == null ? '2px' : `max(2px, ${value / max * 100}%)` }}
              title={`${labels[series]}: ${displayNumber(value)}`}>
              {value != null && <span>{displayNumber(value)}</span>}
            </span>
          </div>)}
        </div>
        <time dateTime={point.date}>{mewsTrendDate.format(new Date(point.date + 'T00:00:00Z'))}</time>
      </li>)}
    </ul>
  </>;
}

function MewsDashboard({ metrics }: { metrics?: MewsMetrics }) {
  const [categoryType, setCategoryType] = useState('');
  const [search, setSearch] = useState('');
  const [trendCategory, setTrendCategory] = useState('');
  const availability = metrics?.availability;
  const groups = (availability?.groups ?? [])
    .filter(group => !categoryType || group.type === categoryType)
    .map(group => ({
      ...group,
      categories: group.categories.filter(category => category.name.toLowerCase().includes(search.trim().toLowerCase())),
    }))
    .filter(group => group.categories.length > 0);
  const movements = metrics?.movements;
  const movementDays = (metrics?.movement_trend ?? []).map(day => ({ date: day.date, first: day.arrivals, second: day.departures }));
  const categories = (availability?.groups ?? []).flatMap(group =>
    group.categories.map(category => ({ ...category, type: group.type }))
  );
  const selected = categories.find(category => category.id === trendCategory) ??
    categories.reduce<(typeof categories)[number] | undefined>((top, category) =>
      !top || (category.confirmed ?? -1) > (top.confirmed ?? -1) ? category : top, undefined);
  const hasBlockData = categories.some(category => category.out_of_order !== null);
  const blockedCategories = hasBlockData ? categories.filter(category => (category.out_of_order ?? 0) > 0).length : null;

  return <div className="mews-dashboard">
    <div className="metric-grid">
      <MetricCard kind="arrivals" label="Scheduled arrivals" value={movements?.arrivals.reservations}
        detail={movements?.arrivals.guests == null ? 'Guest count unavailable' : `${displayNumber(movements.arrivals.guests)} guests`}/>
      <MetricCard kind="guests" label="Scheduled departures" value={movements?.departures.reservations}
        detail={movements?.departures.guests == null ? 'Guest count unavailable' : `${displayNumber(movements.departures.guests)} guests`}/>
      <MetricCard kind="rooms" label="Categories reporting" value={availability?.category_count}
        detail={availability?.expected_category_count ? `Of ${availability.expected_category_count} active accommodation categories` : 'Availability coverage'}/>
      <MetricCard kind="blocked" label="Categories with out-of-order units" value={blockedCategories}
        detail="Each affected category counted once"/>
    </div>
    <div className="dashboard-grid">
      <section className="panel">
        <div className="panel-heading">
          <div><h2>Scheduled movements</h2><p>Arriving and departing reservations over seven days</p></div>
        </div>
        <MewsTrend points={movementDays} labels={['Arrivals', 'Departures']}/>
        {metrics?.timezone && <p className="panel-footnote">Reporting days follow the property time zone ({metrics.timezone}).</p>}
      </section>
      <section className="panel">
        <div className="panel-heading"><div><h2>Category availability</h2><p>Usable and booked or blocked units over seven days</p></div></div>
        {selected ? <>
          <div className="mews-category-filters mews-trend-filter">
            <label className="mews-select-field">Room category
              <select value={selected.id} onChange={event => setTrendCategory(event.target.value)}>
                {availability?.groups.map(group => (
                  <optgroup label={group.type} key={group.type}>
                    {group.categories.map(category => <option value={category.id} key={category.id}>{category.name}</option>)}
                  </optgroup>
                ))}
              </select>
            </label>
          </div>
          <MewsTrend points={selected.trend.map(day => ({ date: day.date, first: day.usable, second: day.occupied }))}
            labels={['Usable', 'Booked or blocked']}/>
        </> : <p className="muted">No room availability was imported for this date.</p>}
      </section>
    </div>
    <section className="panel">
      <div className="panel-heading">
        <div><h2>Room availability by category</h2><p>Figures are shown separately because room categories can share inventory.</p></div>
        {!!availability?.category_count && <span>{availability.category_count} of {availability.expected_category_count} categories</span>}
      </div>
      {availability?.category_count ? <>
        <div className="mews-category-filters">
          <label className="mews-select-field">Category type<select value={categoryType} onChange={event => setCategoryType(event.target.value)}>
            <option value="">All types</option>
            {availability.groups.map(group => <option value={group.type} key={group.type}>{group.type} ({group.categories.length})</option>)}
          </select></label>
          <label>Find a category<input type="search" value={search} onChange={event => setSearch(event.target.value)} placeholder="Search by name"/></label>
        </div>
        {groups.length ? <div className="mews-category-table" tabIndex={0} role="region" aria-label="Room availability by category">
          <table>
            <thead><tr><th scope="col">Room category</th><th scope="col">Usable units</th><th scope="col">Booked or blocked</th><th scope="col">Confirmed reservations</th><th scope="col">Out of order</th></tr></thead>
            {groups.map(group => <tbody key={group.type}>
              <tr className="mews-category-group"><th scope="rowgroup" colSpan={5}>{group.type}</th></tr>
              {group.categories.map(category => <tr key={category.id}>
                <th scope="row">{category.name}</th>
                <td>{displayNumber(category.usable)}</td>
                <td>{displayNumber(category.occupied)}</td>
                <td>{displayNumber(category.confirmed)}</td>
                <td>{displayNumber(category.out_of_order)}</td>
              </tr>)}
            </tbody>)}
          </table>
        </div> : <p className="muted">No categories match your filters.</p>}
      </> : <p className="muted">No room availability was imported for this date.</p>}
    </section>
  </div>;
}

const cloudbedsMetricGroups = [
  { label: 'Occupancy', rows: [
    ['guestsInHouse', 'Guests in house'], ['roomsOccupied', 'Occupied rooms'],
    ['percentageOccupied', 'Occupancy', '%'], ['capacity', 'Reported capacity'],
    ['stayovers', 'Stayovers'], ['inHouse', 'Reported in-house count'],
  ] },
  { label: 'Booking activity', rows: [
    ['arrivals', 'Arrivals'], ['arrivalsConfirmed', 'Confirmed arrivals'],
    ['departures', 'Departures'], ['departuresConfirmed', 'Confirmed departures'],
    ['bookings', 'Bookings'], ['cancellations', 'Cancellations'],
  ] },
  { label: 'Room blocks', rows: [
    ['roomsBlocked', 'Blocked rooms'], ['percentageBlocked', 'Rooms blocked', '%'],
  ] },
] as const;

function CloudbedsDashboardPanel({ report }: { report: CloudbedsDashboard }) {
  const metrics = report.metrics;
  const roomBlocks = metrics?.roomBlocks;
  return <section className="panel cloudbeds-daily-report">
    <div className="panel-heading"><div><h2>Cloudbeds daily report</h2>
      <p role="status">{report.status.error === 'cache_warming' && !metrics
        ? 'Fetching today’s report from Cloudbeds.' : refreshStatus(report.status)}</p>
    </div></div>
    {metrics && <div className="cloudbeds-report-grid">{cloudbedsMetricGroups.map(group =>
      <table className="cloudbeds-dashboard-table" key={group.label}>
      <caption>{group.label}</caption>
      <tbody>
        {group.rows.map(([key, label, suffix]) => <tr key={key}>
          <th scope="row">{label}</th><td>{displayNumber(metrics[key])}{metrics[key] != null && suffix}</td>
        </tr>)}
        {group.label === 'Room blocks' && roomBlocks && Object.entries({
          blocked_dates: 'Blocked dates', courtesy_hold: 'Courtesy holds',
          out_of_service: 'Out of service', allotment_block: 'Allotment blocks',
        }).map(([key, label]) => <tr key={key}><th scope="row">{label}</th><td>{displayNumber(roomBlocks[key])}</td></tr>)}
      </tbody>
    </table>)}</div>}
  </section>;
}

function DashboardView({ data, loading, date, provider }: { data: Dashboard | null; loading: boolean; date: string; provider: string }) {
  const slow = useSlowResponse(loading);
  const pendingSections = data ? dashboardPendingSections(data) : [];
  const occupancyStatus = data?.dataStatus?.occupancy;
  const occupancyRefreshing = pendingSections.includes('occupancy');
  const occupancyWaitingDetail = occupancyStatus?.error === 'provider_rate_limited'
    ? 'Waiting for Mews' : 'Syncing availability';
  const reservationsRefreshing = pendingSections.includes('reservations');
  const showingSavedOccupancy = Boolean(occupancyStatus?.reconciled_at && !occupancyStatus.fresh);
  const rateLimitedSections = data ? dashboardSectionStatuses(data)
    .filter(([, status]) => status?.error === 'provider_rate_limited')
    .map(([section]) => section) : [];
  const waitingSections = pendingSections.filter(section =>
    !rateLimitedSections.includes(section) && (section !== 'occupancy' || !showingSavedOccupancy));
  const isMews = data?.provider === 'Mews';
  const activities: ChartItem[] = data ? [
    { label: 'Arrivals', value: data.arrivalsToday, tone: 'arrivals' },
    { label: 'Departures', value: data.departuresToday, tone: 'departures' },
    { label: 'Bookings', value: data.activity?.bookings, tone: 'bookings' },
    { label: 'Cancellations', value: data.activity?.cancellations, tone: 'cancellations' },
    { label: 'Stayovers', value: data.activity?.stayovers, tone: 'stayovers' },
  ] : [];
  return <section className="dashboard">
    <div className="page-heading"><div><h1>Hotel overview</h1><p>{provider} reporting for {date}</p></div><span className="report-caption">{data?.isFuture ? "Future bookings" : "PMS report"}</span></div>
    {loading && (slow ? <DashboardSkeleton provider={provider}/> : <p role="status">Loading report…</p>)}
    {!loading && !data && <div className="empty-report"><h2>No report to display</h2><p>Select a property and report date. If a request failed, check the message above.</p></div>}
    {!loading && data && <div className="dashboard-report">{data.dataStatus ? <>
      {waitingSections.length > 0 && <p role="status" className="dashboard-sync-status">Waiting for {pendingListFormat.format(waitingSections)}.</p>}
      {rateLimitedSections.length > 0 && <p role="status" className="dashboard-sync-status">Mews is limiting requests for {pendingListFormat.format(rateLimitedSections)}. Sync will retry automatically.</p>}
      {showingSavedOccupancy && <p role="status" className="panel-footnote">{occupancyStatus?.source === 'daily_history'
        ? refreshStatus(occupancyStatus) : "Showing room counts from the last occupancy sync."}</p>}
      {data.isFuture && <p className="panel-footnote">Today at the property is {data.reportingToday}. Reservation figures for {date} can change before that date.</p>}
      {data.reservationActivity?.status?.reconciled_at && !data.reservationActivity.status.fresh &&
        <p role="status" className="panel-footnote">Reservation figures · {refreshStatus(data.reservationActivity.status)}</p>}
      <div className="metric-grid dashboard-summary-grid">
        <MetricCard retrievalMs={data.retrievalMs?.occupancy} kind="rooms" label="Booked occupancy" value={data.kpis.occupancyToday} detail="Selected night" suffix="%"/>
        <MetricCard retrievalMs={data.retrievalMs?.occupancy} kind="rooms" label={data.isFuture ? "Rooms booked so far" : "Booked rooms"} value={data.kpis.roomsOccupied} detail={data.kpis.physicalRooms == null ? occupancyRefreshing ? occupancyWaitingDetail : "Room inventory unavailable" : `${data.kpis.physicalRooms} ${data.occupancyBasis ? "active accommodation units" : "physical rooms"}${data.occupancyScope ? ` in ${data.occupancyScope}` : ""}`}/>
        <MetricCard retrievalMs={data.retrievalMs?.occupancy} kind="rooms" label={data.isFuture ? "Rooms unbooked so far" : "Unbooked rooms"} value={data.kpis.roomsAvailable} detail={data.kpis.roomsAvailable == null ? occupancyRefreshing ? occupancyWaitingDetail : "Room availability unavailable" : data.occupancyBasis ? data.occupancyScope ? `Usable rooms in ${data.occupancyScope}` : "Usable accommodation" : "Configured physical rooms"}/>
        <MetricCard retrievalMs={data.retrievalMs?.bookings} kind="rooms" label="New bookings" value={data.bookingActivity?.count} detail="Created on this date within cached stay coverage"/>
        <MetricCard retrievalMs={data.retrievalMs?.reservations} kind="arrivals" label="Scheduled arrivals" value={data.arrivalsToday} detail={data.arrivalsToday == null && reservationsRefreshing ? "Syncing reservations" : "Reservations"}/>
        <MetricCard retrievalMs={data.retrievalMs?.reservations} kind="arrivals" label="Scheduled departures" value={data.departuresToday} detail={data.departuresToday == null && reservationsRefreshing ? "Syncing reservations" : "Reservations"}/>
      </div>
      {data.cloudbedsDashboard && <CloudbedsDashboardPanel report={data.cloudbedsDashboard}/>}
      {data.operationalOccupancy && <OperationalOccupancyPanel report={data.operationalOccupancy} retrievalMs={data.retrievalMs?.operationalOccupancy}/>}
      <div className="dashboard-grid">
      {data.reservationActivity && <section className="panel">
        <div className="panel-heading"><div><h2>Reservations for the selected night</h2>
          <p>{data.reservationActivity.total == null ? "Reservation data unavailable" : `${data.reservationActivity.total} reservations overlap this night${data.occupancyScope ? " across the property" : ""}`}</p></div>
          {data.reservationActivity.total != null && <RetrievalTime milliseconds={data.retrievalMs?.reservations}/>}
        </div>
        {Object.keys(data.reservationActivity.byStatus).length > 0 && <RecordBars label="Reservations by status" items={
          Object.entries(data.reservationActivity.byStatus).map(([status, count]) => ({ label: status.replaceAll("_", " "), value: count, tone: "bookings" }))
        }/>}
        {data.reservationActivity.averageStayNights != null && <p>Average scheduled stay: {data.reservationActivity.averageStayNights} nights</p>}
      </section>}
      <section className="panel occupancy-panel">
        <div className="panel-heading"><div><h2>Booked occupancy</h2><p>{data.occupancyBasis ? data.occupancyScope ? `Confirmed bookings as a share of usable rooms in ${data.occupancyScope}` : "Confirmed bookings as a share of usable accommodation" : "Share of configured rooms booked for the selected night"}</p></div>
          {data.kpis.occupancyToday != null && <RetrievalTime milliseconds={data.retrievalMs?.occupancy}/>}
        </div>
        <OccupancyGauge value={data.kpis.occupancyToday}/>
        {data.roomInventory && <div className="occupancy-details">
          <span>{data.roomInventory.active_rooms_reported == null ? "PMS room resources" : "Active PMS rooms"}</span>
          <strong>{displayNumber(data.roomInventory.active_rooms_reported ?? data.roomInventory.record_count)}</strong>
        </div>}
        <ul>{Object.entries(data.dataStatus).map(([name, status]) => <li key={name}>
          {name[0].toUpperCase() + name.slice(1)} &middot; {refreshStatus(status)}
        </li>)}</ul>
      </section>
      </div>
      {data.isFuture ? <p className="panel-footnote">Posted revenue and payments are available for property dates through today.</p> :
       data.financial && <div className="dashboard-grid">{Object.entries(data.financial).map(([label, result]) => <section className="panel" key={label}>
        <div className="panel-heading"><div><h2>{label === "revenue" ? "Revenue" : "Payments"}</h2><p>Selected reporting date</p></div>
          {result.totals != null && <RetrievalTime milliseconds={data.retrievalMs?.[label]}/>}
        </div>
        {result.totals != null && !result.status.fresh && <p>Last synced figures (refresh pending)</p>}
        {result.totals == null ? <p>{result.status.error === 'provider_rate_limited' ? 'The provider is limiting requests. Financial sync will retry.' : result.status.error?.replaceAll("_", " ") ?? "Awaiting a fresh financial sync"}</p>
          : Object.keys(result.totals).length === 0 ? <p>No matching transactions</p>
          : <ul className="financial-totals">{Object.entries(result.totals).map(([currency, amount]) => <li key={currency}>
            {new Intl.NumberFormat(undefined, { style: "currency", currency }).format(Number(amount))}
          </li>)}</ul>}
      </section>)}</div>}
    </> : isMews ? <MewsDashboard key={data.mews_metrics?.report_date} metrics={data.mews_metrics}/> : data.report_type === 'daily_reservations' ? <>
      <section className="panel"><div className="panel-heading"><div><h2>Reservation activity</h2><p>Reservations by scheduled check-in and check-out date</p></div></div>
        <RecordBars label="Reservations by scheduled date" items={[{ label: 'Scheduled arrivals', value: data.arrivalsToday, tone: 'arrivals' }, { label: 'Scheduled departures', value: data.departuresToday, tone: 'departures' }]}/>
        <p className="panel-footnote">Historical occupancy and room blocks are unavailable for this date.</p>
      </section>
    </> : <>
      <div className="metric-grid"><MetricCard kind="rooms" label="Occupied rooms" value={data.kpis.roomsOccupied} detail="Reported room count"/><MetricCard kind="guests" label="Guests in house" value={data.kpis.guestsInHouse} detail="Reported guest count"/><MetricCard kind="arrivals" label="Expected arrivals" value={data.arrivalsToday} detail={`Report date: ${date}`}/><MetricCard kind="blocked" label="Blocked rooms" value={data.kpis.roomsBlocked} detail="Reported room blocks"/></div>
      <div className="dashboard-grid">
        <section className="panel activity-panel"><div className="panel-heading"><div><h2>Daily activity</h2><p>Reported counts for the selected day</p></div><span>{date}</span></div><RecordBars label="Daily hotel activity counts" items={activities}/><p className="activity-scale-note">Bar lengths compare counts within this report.</p><div className="activity-pair"><div><span>Confirmed arrivals</span><strong>{displayNumber(data.activity?.arrivalsConfirmed)}</strong></div><div><span>Confirmed departures</span><strong>{displayNumber(data.activity?.departuresConfirmed)}</strong></div></div></section>
        <section className="panel occupancy-panel"><div className="panel-heading"><div><h2>Room occupancy</h2><p>Reported percentage</p></div></div><OccupancyGauge value={data.kpis.occupancyToday}/><div className="occupancy-details"><span>Occupied rooms</span><strong>{displayNumber(data.kpis.roomsOccupied)}</strong></div><div className="occupancy-details"><span>Departures</span><strong>{displayNumber(data.departuresToday)}</strong></div></section>
      </div>
      <section className="panel"><div className="panel-heading"><div><h2>Room blocks</h2><p>Categories reported by the property</p></div></div><div className="block-grid">{[['Allotment blocks', 'allotment_block'], ['Blocked dates', 'blocked_dates'], ['Courtesy holds', 'courtesy_hold'], ['Out of service', 'out_of_service']].map(([label, key]) => <div key={key}><span>{label}</span><strong>{displayNumber(data.roomBlocks?.[key])}</strong></div>)}</div></section>
    </>}</div>}
  </section>;
}

export default function Interface() {
  useScrollTilt();
  const [user, setUser] = useState('');
  const [ready, setReady] = useState(false);
  const [sessionAttempt, setSessionAttempt] = useState(0);
  const [sessionError, setSessionError] = useState(false);
  const [signup, setSignup] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [page, setPage] = useState('Chat');
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [hotel, setHotel] = useState('');
  const [hotels, setHotels] = useState<{ id: string; name: string; property_name?: string; latest_date: string | null; available_dates?: string[] }[]>([]);
  const [date, setDate] = useState(() => new Date().toLocaleDateString('en-CA'));
  const [messages, setMessages] = useState<Message[]>([]);
  const [animatedReply, setAnimatedReply] = useState<Message | null>(null);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [question, setQuestion] = useState('');
  const [busy, setBusy] = useState(false);
  const slowAnswer = useSlowResponse(busy);
  const isMobile = useSyncExternalStore(subscribeToMobileLayout, isMobileLayout);
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<Dashboard | null>(null);
  const [dashboardError, setDashboardError] = useState('');
  const selectedProperty = hotels.find(property => property.id === hotel);
  const hotelLabel = selectedProperty?.property_name || selectedProperty?.name || 'Cloudbeds';
  const chatDate = date;
  const workspace = useRef<HTMLDivElement>(null);
  const chatContent = useRef<HTMLElement>(null);
  const messageList = useRef<HTMLDivElement>(null);
  const historyHeading = useRef<HTMLHeadingElement>(null);
  const historyButton = useRef<HTMLButtonElement>(null);
  const historyAnchor = useRef<HTMLDivElement>(null);
  const navigation = useRef<HTMLElement>(null);
  useEffect(() => {
    const root = workspace.current;
    const viewport = window.visualViewport;
    if (!root || !viewport || page !== 'Chat' || !isMobile) return;
    const resize = () => {
      if (viewport.scale === 1) root.style.setProperty('--chat-viewport-height', `${viewport.height}px`);
    };
    resize();
    viewport.addEventListener('resize', resize);
    return () => {
      viewport.removeEventListener('resize', resize);
      root.style.removeProperty('--chat-viewport-height');
    };
  }, [page, user, isMobile]);
  useLayoutEffect(() => {
    const nav = navigation.current;
    if (!nav) return;
    const updateHighlight = () => {
      const active = nav.querySelector<HTMLElement>('[aria-current="page"]');
      if (!active) return;
      nav.style.setProperty('--nav-x', `${active.offsetLeft}px`);
      nav.style.setProperty('--nav-y', `${active.offsetTop}px`);
      nav.style.setProperty('--nav-width', `${active.offsetWidth}px`);
      nav.style.setProperty('--nav-height', `${active.offsetHeight}px`);
    };
    updateHighlight();
    const observer = new ResizeObserver(updateHighlight);
    observer.observe(nav);
    nav.querySelectorAll('button').forEach(button => observer.observe(button));
    void document.fonts.ready.then(() => { if (nav.isConnected) updateHighlight(); });
    return () => observer.disconnect();
  }, [page, user, sidebarCollapsed]);
  async function api(path: string, body?: unknown, signal?: AbortSignal) {
    const response = await fetch('/api' + path, { credentials: 'include', signal, ...(body !== undefined ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) });
    const result = await response.json().catch(() => ({}));
    if (response.status >= 500 && !result.detail) throw new Error('The local API is temporarily unavailable. Please try again shortly.');
    if (!response.ok) {
      if (response.status === 401) {
        setUser(''); startChat(); setHistoryOpen(false); setData(null);
        throw Object.assign(new Error(typeof result.detail === 'string' ? result.detail : 'Please log in.'), { status: 401 });
      }
      throw new Error(typeof result.detail === 'string' ? result.detail : response.status === 422 ? 'Please check your entries. Passwords must contain 15ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“128 characters.' : 'The request could not be completed. Check the hotel and snapshot date.');
    }
    return result;
  }
  useEffect(() => {
    const controller = new AbortController();
    let retry: number | undefined;
    const timeout = window.setTimeout(() => {
      controller.abort();
      window.clearTimeout(retry);
      setSessionError(true);
    }, 10000);

    async function restoreSession(attempt = 0) {
      try {
        const response = await fetch('/api/auth/session', { credentials: 'include', signal: controller.signal });
        if (response.status < 500 && !response.ok) {
          window.clearTimeout(timeout);
          setSessionError(true);
          return;
        }
        if (!response.ok) throw new Error('Session check failed');
        const session = await response.json();
        if (!controller.signal.aborted) {
          window.clearTimeout(timeout);
          setUser(session.user?.email ?? '');
          setReady(true);
        }
      } catch {
        if (controller.signal.aborted) return;
        if (attempt < 2) {
          retry = window.setTimeout(() => void restoreSession(attempt + 1), 500 * (attempt + 1));
        } else {
          window.clearTimeout(timeout);
          setSessionError(true);
        }
      }
    }
    void restoreSession();

    return () => {
      window.clearTimeout(timeout);
      window.clearTimeout(retry);
      controller.abort();
    };
  }, [sessionAttempt]);
  useEffect(() => {
    if (!user) return;
    const controller = new AbortController();
    api('/hotels', undefined, controller.signal).then(items => {
      if (controller.signal.aborted) return;
      setHotels(items);
      if (items.length) { setHotel(items[0].id); if (items[0].latest_date) setDate(items[0].latest_date); }
      else { setHotel(''); setError('No PMS properties are available for this account.'); }
    }).catch(e => { if (e.name !== 'AbortError') setError(e.message); });
    return () => controller.abort();
  }, [user]);
  useEffect(() => {
    setConversations([]);
  }, [user]);
  useEffect(() => {
    if (!historyOpen || page !== 'Chat') return;
    historyHeading.current?.focus({ preventScroll: true });

    function dismissOutside(event: PointerEvent) {
      if (event.target instanceof Node && !historyAnchor.current?.contains(event.target)) {
        setHistoryOpen(false);
      }
    }
    function dismissOnEscape(event: KeyboardEvent) {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setHistoryOpen(false);
      historyButton.current?.focus({ preventScroll: true });
    }

    document.addEventListener('pointerdown', dismissOutside, true);
    document.addEventListener('keydown', dismissOnEscape);
    return () => {
      document.removeEventListener('pointerdown', dismissOutside, true);
      document.removeEventListener('keydown', dismissOnEscape);
    };
  }, [historyOpen, page]);
  useLayoutEffect(() => {
    const content = isMobile ? messageList.current : chatContent.current;
    if (!content || !messages.length) return;
    const newest = content.querySelector<HTMLElement>('[data-new-answer]');
    if (newest && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const top = newest.getBoundingClientRect().top - content.getBoundingClientRect().top;
      content.scrollTop += top - 12;
    } else {
      content.scrollTop = content.scrollHeight;
    }
  }, [messages, busy, slowAnswer, page, animatedReply, isMobile]);
  useLayoutEffect(() => {
    if (!user || !hotel) return;
    const controller = new AbortController();
    setLoading(true);
    setDashboardError('');
    setData(null);
    let refresh: number | undefined;
    async function loadDashboard(delay = 1000) {
      let needsRetry = false;
      try {
        if (document.hidden) return;
        const result: Dashboard = await api('/hotels/dashboard', { hotel_id: hotel, snapshot_date: date }, controller.signal);
        if (controller.signal.aborted) return;
        setDashboardError('');
        setData(result);
        needsRetry = dashboardPendingSections(result).length > 0;
      } catch (error) {
        needsRetry = true;
        if (!controller.signal.aborted) setDashboardError((error as Error).message);
      } finally {
        if (!controller.signal.aborted) {
          if (!document.hidden) setLoading(false);
          const nextDelay = needsRetry ? delay : DASHBOARD_REFRESH_MS;
          const nextBackoff = needsRetry ? Math.min(delay * 2, DASHBOARD_REFRESH_MS) : 1000;
          refresh = window.setTimeout(() => void loadDashboard(nextBackoff), nextDelay);
        }
      }
    }
    void loadDashboard();
    return () => {
      controller.abort();
      window.clearTimeout(refresh);
    };
  }, [hotel, date, user]);
  async function authenticate(event: FormEvent) {
    event.preventDefault(); setAuthBusy(true); setError(''); setNotice('');
    try { const r = await api(signup ? '/auth/signup' : '/auth/login', { email, password }); setPassword(''); if (signup) { setSignup(false); setNotice('Account created. Sign in with your email and password.'); } else setUser(r.user.email); } catch(e) { setError((e as Error).message); } finally { setAuthBusy(false); }
  }
  function startChat() {
    setAnimatedReply(null);
    setConversationId(null);
    setMessages([]);
    setQuestion('');
    setError('');
  }

  async function ask(text: string) {
    const questionText = text.trim();
    if (!questionText || busy || !hotel) return;

    const id = conversationId ?? Array.from(crypto.getRandomValues(new Uint32Array(4)), value => value.toString(16).padStart(8, '0')).join('');
    const previous = messages;
    setAnimatedReply(null);
    const pending: Message[] = [...previous, { role: 'user', text: questionText, sentAt: new Date().toISOString() }];
    setMessages(pending);
    setQuestion('');
    setBusy(true);
    setError('');

    try {
      const started = performance.now();
      const result = await api(`/hotels/${hotel}/chat`, {
        question: questionText,
        snapshot_date: chatDate,
        history: previous.slice(-12).map(({ role, text }) => ({ role, text: text.slice(0, 4000) })),
      });
      const reply: Message = {
        role: 'assistant', text: result.answer, sentAt: new Date().toISOString(),
        responseMs: performance.now() - started,
      };
      const completed = [...pending, reply];
      const conversation = { id, hotel, date: chatDate, updatedAt: new Date().toISOString(), messages: completed };
      const saved = new Map(conversations.map(item => [item.id, item]));
      saved.set(id, conversation);
      const latest = [...saved.values()].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
      setConversationId(id);
      setAnimatedReply(reply);
      setMessages(completed);
      setConversations(latest);
    } catch (error) {
      if (!(error instanceof Error && 'status' in error && error.status === 401)) {
        setMessages(previous);
        setQuestion(questionText);
      }
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function changeScope(nextHotel: string, nextDate: string) {
    startChat();
    setHotel(nextHotel);
    setDate(nextDate);
    setData(null);
  }

  function openConversation(conversation: Conversation) {
    changeScope(conversation.hotel, conversation.date);
    setConversationId(conversation.id);
    setMessages(conversation.messages);
    setHistoryOpen(false);
    historyButton.current?.focus();
  }

  if (!ready) return <div className="opening-screen">
    {sessionError ? <div>
      <p role="alert">Couldn’t check your session. Try again.</p>
      <button type="button" className="primary" onClick={() => {
        setSessionError(false);
        setSessionAttempt(attempt => attempt + 1);
      }}>Retry</button>
    </div> : <span role="status">Opening your workspace...</span>}
  </div>;
  if (!user) return (
    <div className="auth-screen">
      <section className="auth-story">
        <div className="brand" aria-label="Virgo AI"><span className="brand-script">Virgo</span><span className="brand-ai">AI</span></div>

      </section>
      <div className="auth-form-side"><form className="auth-card" onSubmit={authenticate}>
        <h1>{signup ? 'Create an account' : 'Welcome back'}</h1>{signup && <p>Use your administrator-approved email.</p>}
        <label>Email address<input type="email" autoComplete="email" placeholder="you@yourhotel.com" required value={email} onChange={event => setEmail(event.target.value)}/></label>
        <label>Password<input type="password" autoComplete={signup ? 'new-password' : 'current-password'} minLength={signup ? 15 : 1} maxLength={128} required value={password} onChange={event => setPassword(event.target.value)}/></label>
        {signup && <small>Choose a password of at least 15 characters.</small>}
        {error && <p role="alert" className="error">{error}</p>}{notice && <p className="auth-notice" role="status">{notice}</p>}
        <button className="primary" disabled={authBusy}>{authBusy ? 'Please wait...' : signup ? 'Create account' : 'Sign in'}</button>
        <button type="button" className="text-button auth-switch" onClick={() => { setSignup(!signup); setError(''); setNotice(''); }}>{signup ? 'Already registered? Sign in' : 'New here? Create an account'}</button>
      </form></div>
    </div>
  );
  function renderScope() {
    return (
      <div className="scope" aria-label="Hotel and report date">
        <label className="property-select">
          <span>Property</span>
          <select value={hotel} disabled={busy || !hotels.length} onChange={event => {
            const property = hotels.find(item => item.id === event.target.value);
            if (property) changeScope(property.id, property.latest_date || date);
          }}>
            {!hotels.length && <option value="">No hotels available</option>}
            {hotels.map(property => <option key={property.id} value={property.id}>{property.property_name || property.name}</option>)}
          </select>
        </label>
        <div className="property-options" role="group" aria-label="Select hotel" style={{ '--property-count': Math.max(hotels.length, 1), '--property-index': Math.max(hotels.findIndex(property => property.id === hotel), 0) } as CSSProperties}>
          {!!hotels.length && <span className="property-slider" aria-hidden="true"/>}
          {!hotels.length && <span className="property-empty">No hotels available</span>}
          {hotels.map(property => (
            <button type="button" className="property-option" key={property.id} aria-pressed={hotel === property.id} disabled={busy} onClick={() => {
              if (hotel !== property.id) changeScope(property.id, property.latest_date || date);
            }}>
              <svg className="hotel-building" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true"><path d="M5 21V4h14v17M3 21h18M10 21v-5h4v5M8 7h2m4 0h2M8 11h2m4 0h2"/></svg>
              <span>{property.property_name || property.name}</span>
            </button>
          ))}
        </div>
        <ReportDatePicker value={date} disabled={busy}
          availableDates={selectedProperty?.available_dates} onChange={nextDate => {
            if (nextDate !== date) changeScope(hotel, nextDate);
          }}/>
      </div>
    );
  }

  const accountName = user.split('@')[0].replace(/[._-]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase()).trim() || user;
  const suggestedQuestions = messages.length === 0 && <div className="suggestions" aria-label="Suggested questions">
    {suggestions.map((suggestion, index) => <button key={suggestion} type="button" disabled={busy || !hotel}
      onClick={() => void ask(suggestion)}><NavigationIcon name={['Dashboards', 'Inbox', 'Today', 'Confidence'][index]}/><span>{suggestion}</span></button>)}
  </div>;

  async function signOut() {
    try {
      await api('/auth/logout', {});
      setUser(''); startChat(); setHistoryOpen(false); setData(null);
    } catch (event) {
      setError((event as Error).message);
    }
  }

  return (
    <div ref={workspace} className={`workspace reference-layout${page === 'Chat' ? ' workspace-chat' : ''}${sidebarCollapsed ? ' sidebar-collapsed' : ''}`}>
      <aside className="sidebar" id="workspace-navigation">
        <div className="brand" aria-label="Virgo AI"><span className="brand-script">Virgo</span><span className="brand-ai">AI</span></div>
        <nav ref={navigation} aria-label="Main navigation">
          <span className="navigation-slider" aria-hidden="true"/>
          {['Today', 'Inbox', 'Chat', 'Flows', 'Dashboards', 'Library', 'Integrations', 'Memory', 'Confidence'].map(item => (
            <button key={item} disabled={busy || !['Chat', 'Dashboards'].includes(item)} data-placeholder={!['Chat', 'Dashboards'].includes(item) || undefined} title={['Chat', 'Dashboards'].includes(item) ? item : 'Coming later'} aria-current={page === item ? 'page' : undefined} className={page === item ? 'nav-item active' : 'nav-item'} onClick={() => { setPage(item); setError(''); }}>
              <NavigationIcon name={item}/><span>{item}</span>
            </button>
          ))}
        </nav>
        <div className="sidebar-bottom">
          <span className="avatar">{user[0]?.toUpperCase()}</span>
          <span className="user-email" title={user}>{user}</span>
          <button className="text-button" disabled={busy} onClick={signOut}>Sign out</button>
        </div>
      </aside>
      <main className="main">
        <WorkspaceNavigation page={page} sidebarCollapsed={sidebarCollapsed}
          onToggleSidebar={() => setSidebarCollapsed(value => !value)}>
            <div className="mobile-account">
              <span title={user}>{accountName}</span>
              <button type="button" disabled={busy} onClick={signOut}>Sign out</button>
            </div>
            {page === 'Chat' && <div className="history-anchor" ref={historyAnchor}>
              <button ref={historyButton} type="button" className="chat-action history-toggle"
                aria-expanded={historyOpen} aria-controls="chat-history"
                onClick={() => setHistoryOpen(open => !open)}>
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12a9 9 0 1 1 2.6 6.4M3 6v6h6m3-5v5l3 2"/></svg>
                Chat history
              </button>
              <section id="chat-history" className="chat-history" data-open={historyOpen}
                inert={!historyOpen} aria-labelledby="chat-history-title">
                <header className="chat-history-header">
                  <h2 id="chat-history-title" ref={historyHeading} tabIndex={-1}>Chat history</h2>
                  <button type="button" className="chat-action chat-history-close" onClick={() => {
                    setHistoryOpen(false);
                    historyButton.current?.focus();
                  }} aria-label="Close chat history">×</button>
                </header>
                  {conversations.length ? <ul>{conversations.map(conversation => {
                    const property = hotels.find(item => item.id === conversation.hotel);
                    return <li key={conversation.id}><button type="button" disabled={busy || !property}
                      className="chat-history-entry" aria-current={conversationId === conversation.id ? 'true' : undefined}
                      onClick={() => openConversation(conversation)}>
                      <span className="chat-history-icon"><NavigationIcon name="Chat"/></span>
                      <span className="chat-history-details">
                        <strong>{conversation.messages[0]?.text || 'Conversation'}</strong>
                        <small>{property?.property_name || property?.name || 'Property unavailable'}</small>
                      </span>
                      <time dateTime={conversation.updatedAt}>{chatHistoryDate.format(new Date(conversation.updatedAt))}</time>
                    </button></li>;
                  })}</ul> : <p className="chat-history-empty">Your conversations will appear here after your first reply.</p>}
              </section>
            </div>}
            {page === 'Chat' && messages.some(message => message.role === 'assistant') && (
              <button type="button" className="chat-action new-chat" disabled={busy} onClick={() => {
                startChat();
                setHistoryOpen(false);
              }}>
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
                New chat
              </button>
            )}
            <div className="header-actions">
              <div className="header-property-panel"><span className="property-panel-label">Property source</span>{renderScope()}</div>
            </div>
        </WorkspaceNavigation>
        {error && <div className="error banner" role="alert">{error}</div>}
        {page === 'Dashboards' && dashboardError && <div className="error banner" role="status">
          {data ? 'Dashboard refresh failed. Showing the last loaded report while we retry.' : dashboardError}
        </div>}
        {page === 'Chat' ? (
          <div className="chat-shell">
              <section className={`chat ${messages.length ? 'chat-conversation' : 'chat-empty'}`}
                ref={chatContent} tabIndex={messages.length && !isMobile ? 0 : undefined} aria-label="Hotel chat">
                {messages.length === 0 && <div className="welcome"><h1>Welcome Virgo-AI</h1></div>}
                {messages.length > 0 && (
                  <div className="messages" ref={messageList} aria-live="polite" tabIndex={isMobile ? 0 : undefined} role="region" aria-label="Conversation">
                    {messages.map((message, index) => (
                      <article key={index} className={`message ${message.role}`}
                        data-new-answer={message === animatedReply ? true : undefined}>
                        <div className="message-label">{message.role === 'user' && <span className="message-avatar" aria-hidden="true">{user[0]?.toUpperCase()}</span>}{message.role === 'user' ? 'You' : 'Virgo AI'}</div>
                        {message.role === 'assistant'
                          ? <AnswerContent text={message.text}/>
                          : <p>{message.text}</p>}
                        {message.role === 'assistant' && <RetrievalTime milliseconds={message.responseMs} chat/>}
                        <time className="message-time" dateTime={message.sentAt}>{messageTime.format(new Date(message.sentAt))}</time>
                      </article>
                    ))}
                    {busy && <div className="message assistant answer-loading" role="status" aria-label="Virgo AI is generating an answer">
                      <div className="message-label">Virgo AI <span className="loading-caption">Preparing your answer</span></div>
                      {slowAnswer && <div className="answer-skeleton" aria-hidden="true">
                        <span className="skeleton-line skeleton-heading"/>
                        <span className="skeleton-line"/>
                        <span className="skeleton-line"/>
                        <span className="skeleton-line skeleton-short"/>
                      </div>}
                    </div>}
                  </div>
                )}
                {isMobile && suggestedQuestions}
                <div className="composer-wrap">
                  <form className="composer" aria-label="Chat composer" onSubmit={event => { event.preventDefault(); void ask(question); }}>
                    <textarea aria-label="Your question" placeholder="Ask about your hotel?" rows={1} aria-describedby="composer-shortcut" maxLength={2000} value={question} disabled={busy} onChange={event => setQuestion(event.target.value)} onKeyDown={event => {
                      if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void ask(question); }
                    }}/>
                    <span id="composer-shortcut" className="sr-only">Shift + Enter for a new line</span>
                    <button className="send" disabled={busy || !hotel || !question.trim()} aria-label="Send question"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m21 3-7 18-4-7-7-4 18-7Z"/><path d="m10 14 5-5"/></svg></button>
                  </form>
                </div>
                {!isMobile && suggestedQuestions}
              </section>
          </div>
        ) : (
<DashboardView data={data} loading={loading} date={date} provider={hotelLabel}/>
        )}
      </main>
    </div>
  );
}
