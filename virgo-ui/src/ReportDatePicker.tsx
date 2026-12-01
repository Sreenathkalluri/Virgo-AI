import { useEffect, useId, useRef, useState } from 'react';

type Props = { value: string; disabled: boolean; availableDates?: string[]; onChange: (date: string) => void };
const iso = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
const parse = (value: string) => new Date(`${value}T12:00:00`);

export default function ReportDatePicker({ value, disabled, availableDates, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const [month, setMonth] = useState(() => parse(value));
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const id = useId();
  const canSelect = (date: string) => !availableDates || availableDates.includes(date);
  const pickerDisabled = disabled || availableDates?.length === 0;
  const visible = open && !pickerDisabled;
  useEffect(() => {
    if (!visible) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [visible]);
  const first = new Date(month.getFullYear(), month.getMonth(), 1, 12);
  const start = new Date(first);
  start.setDate(1 - first.getDay());
  const days = Array.from({ length: 42 }, (_, index) => {
    const date = new Date(start);
    date.setDate(start.getDate() + index);
    return date;
  });
  const select = (date: string) => { if (!canSelect(date)) return; onChange(date); setOpen(false); trigger.current?.focus(); };
  const shift = (amount: number) => setMonth(new Date(month.getFullYear(), month.getMonth() + amount, 1, 12));
  return <div className="report-date date-picker" ref={root} onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false);
  }} onKeyDown={event => {
    if (event.key === 'Escape') { setOpen(false); trigger.current?.focus(); event.stopPropagation(); }
  }}>
    <label htmlFor={`${id}-input`}>Report date</label>
    <div className={availableDates ? 'date-field' : 'date-field native-mobile-date'}>
      <input id={`${id}-input`} aria-label="Report date" type="date" required value={value} disabled={pickerDisabled} min={availableDates?.[0]} max={availableDates?.at(-1)}
        onChange={event => { if (event.target.value && canSelect(event.target.value)) onChange(event.target.value); }}/>
      <button ref={trigger} type="button" className="calendar-toggle" aria-label="Open report calendar"
        aria-expanded={visible} aria-controls={`${id}-calendar`} aria-haspopup="dialog" disabled={pickerDisabled}
        onClick={() => { if (!open) setMonth(parse(value)); setOpen(!open); }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 11h18M7 15h2m3 0h2m3 0h1M7 18h2m3 0h2"/></svg>
      </button>
    </div>
    {visible && <div id={`${id}-calendar`} className="calendar-popover" role="dialog" aria-label="Choose report date">
      <div className="calendar-heading">
        <button type="button" aria-label="Previous month" onClick={() => shift(-1)}>&lt;</button>
        <span aria-live="polite">{month.toLocaleDateString(undefined, { month: 'long', year: 'numeric' })}</span>
        <button type="button" aria-label="Next month" onClick={() => shift(1)}>&gt;</button>
      </div>
      <div className="calendar-weekdays" aria-hidden="true">{['Su','Mo','Tu','We','Th','Fr','Sa'].map(day => <span key={day}>{day}</span>)}</div>
      <div className="calendar-days">{days.map(date => {
        const key = iso(date);
        return <button key={key} type="button" disabled={!canSelect(key)} aria-label={date.toLocaleDateString(undefined, { weekday:'long', year:'numeric', month:'long', day:'numeric' })}
          aria-pressed={key === value} aria-current={key === iso(new Date()) ? 'date' : undefined}
          className={date.getMonth() === month.getMonth() ? '' : 'outside-month'}
          onClick={() => select(key)}>{date.getDate()}</button>;
      })}</div>
      <button className="calendar-today" type="button" disabled={!canSelect(iso(new Date()))} onClick={() => select(iso(new Date()))}>Today</button>
    </div>}
  </div>;
}
