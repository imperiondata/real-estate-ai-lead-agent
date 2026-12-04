'use client';

import React, { useState, useEffect, Suspense } from 'react';
type TimelineEvent = {
  id: string;
  type: string;
  title: string;
  description: string;
  timestamp: string;
  actor: string;
  amount?: number;
};
import { MessageCircle, DollarSign, Calendar, UserPlus, Cpu, AlertCircle, Search, Filter } from 'lucide-react';
import { useSearchParams } from 'next/navigation';

type LeadSummary = {
  id: number;
  name?: string | null;
  phone?: string | null;
  location?: string | null;
  budget?: string | null;
  property_type?: string | null;
  intent?: string | null;
  visit_date?: string | null;
  lead_temperature?: string | null;
  conversion_probability?: number | null;
  funnel_stage?: string | null;
  assigned_agent?: string | null;
};

type Stage = { key: string; label: string; position: number };

type CopilotPayload = {
  profile?: { key?: string; version?: number } | null;
  card_fields?: string[];
  stages?: Stage[];
  lead?: LeadSummary | null;
  events?: {
    event_id?: string;
    event_type?: string;
    timestamp?: string;
    source?: string;
    payload?: { action_type?: string; agent_type?: string };
  }[];
};

function fieldLabel(key: string): string {
  return key.replace(/_/g, ' ');
}

function nextAction(lead: LeadSummary, stages: Stage[], cardFields: string[]): string {
  const missing = cardFields.filter((key) => {
    const value = (lead as Record<string, unknown>)[key];
    return value === null || value === undefined || value === '';
  });
  if (missing.length) {
    return `Ask for the missing qualification fields: ${missing.map(fieldLabel).join(', ')}.`;
  }
  const stage = stages.find(
    (item) => item.label.toLowerCase() === (lead.funnel_stage || '').toLowerCase(),
  );
  const upcoming = stages.find((item) => item.position === (stage?.position ?? 0) + 1);
  if (upcoming) {
    return `Move this lead toward ${upcoming.label}.`;
  }
  return 'No further stage in the active profile. Keep the lead in its current stage.';
}

function SalesCopilotContent() {
  const searchParams = useSearchParams();
  const leadId = searchParams.get('lead_id');
  const [events, setEvents] = useState<TimelineEvent[]>([]);
  const [lead, setLead] = useState<LeadSummary | null>(null);
  const [stages, setStages] = useState<Stage[]>([]);
  const [profileKey, setProfileKey] = useState<string | null>(null);
  const [cardFields, setCardFields] = useState<string[]>([]);
  const [failed, setFailed] = useState(false);
  const [filter, setFilter] = useState<string>('all');

  useEffect(() => {
    const load = async () => {
      if (!leadId) {
        setFailed(true);
        return;
      }
      try {
        // Same-origin route handler. It forwards the jwt cookie server-side,
        // so this page never calls the backend URL directly.
        const res = await fetch(`/api/sales-copilot/${encodeURIComponent(leadId)}`);
        if (!res.ok) {
          setFailed(true);
          setLead(null);
          setCardFields([]);
          setEvents([]);
          return;
        }
        const data = (await res.json()) as CopilotPayload;
        setLead(data.lead ?? null);
        setStages(data.stages ?? []);
        setCardFields(data.card_fields ?? []);
        setProfileKey(data.profile?.key ?? null);
        setEvents(
          (data.events ?? []).map((evt) => ({
            id: evt.event_id ?? '',
            type: evt.event_type ?? '',
            title: (evt.event_type ?? 'event').replace(/[._]/g, ' ').toUpperCase(),
            description: evt.payload?.action_type || evt.source || 'Timeline event recorded.',
            timestamp: evt.timestamp || new Date().toISOString(),
            actor: evt.payload?.agent_type || 'System',
          })),
        );
        setFailed(false);
      } catch {
        setFailed(true);
        setLead(null);
        setCardFields([]);
        setEvents([]);
      }
    };
    load();
  }, [leadId]);

  const filteredEvents = events.filter(e => {
    if (filter === 'all') return true;
    if (filter === 'communications') return e.type.includes('whatsapp') || e.type.includes('email') || e.type.includes('call');
    if (filter === 'payments') return e.type === 'payment.received';
    if (filter === 'system') return e.type === 'system.alert' || e.type === 'site_visit.scheduled' || e.type === 'lead.created';
    if (filter === 'ai') return e.type === 'ai.insight';
    return true;
  });

  const getEventIcon = (type: string) => {
    if (type.includes('whatsapp')) return <MessageCircle className="w-5 h-5 text-green-400" />;
    if (type.includes('payment')) return <DollarSign className="w-5 h-5 text-emerald-400" />;
    if (type.includes('site_visit')) return <Calendar className="w-5 h-5 text-blue-400" />;
    if (type.includes('lead')) return <UserPlus className="w-5 h-5 text-purple-400" />;
    if (type.includes('ai.insight')) return <Cpu className="w-5 h-5 text-indigo-400" />;
    return <AlertCircle className="w-5 h-5 text-gray-400" />;
  };

  const getEventBg = (type: string) => {
    if (type.includes('whatsapp')) return 'bg-green-500/10 border-green-500/20';
    if (type.includes('payment')) return 'bg-emerald-500/10 border-emerald-500/20';
    if (type.includes('site_visit')) return 'bg-blue-500/10 border-blue-500/20';
    if (type.includes('lead')) return 'bg-purple-500/10 border-purple-500/20';
    if (type.includes('ai.insight')) return 'bg-indigo-500/10 border-indigo-500/20';
    return 'bg-gray-800/50 border-gray-700';
  };

  const initials = (lead?.name || '')
    .split(' ')
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0]?.toUpperCase())
    .join('') || '—';
  const score = lead?.conversion_probability ?? null;
  const qualification = lead
    ? cardFields
        .filter((key) => {
          const value = (lead as Record<string, unknown>)[key];
          return value !== null && value !== undefined && value !== '';
        })
        .map((key) => ({ key, label: fieldLabel(key), value: (lead as Record<string, unknown>)[key] }))
    : [];

  return (
    <div className="max-w-5xl mx-auto flex gap-6 h-[calc(100vh-8rem)]">
      
      {/* Left Column: Context & Copilot */}
      <div className="w-1/3 flex flex-col gap-6 hidden lg:flex">
        <div className="bg-[#13131a] border border-gray-800 rounded-2xl p-6 shadow-xl">
          {failed || !lead ? (
            <div className="py-6 text-center">
              <AlertCircle className="w-8 h-8 text-gray-500 mx-auto mb-3" />
              <p className="text-sm text-gray-400">No lead loaded.</p>
              <p className="text-xs text-gray-500 mt-1">
                Open this page with a lead you are authorized to view.
              </p>
            </div>
          ) : (
            <>
              <div className="w-16 h-16 rounded-full bg-gradient-to-tr from-purple-500 to-indigo-500 flex items-center justify-center text-xl font-bold text-white mb-4">
                {initials}
              </div>
              <h2 className="text-xl font-bold text-white">{lead.name || 'Unnamed lead'}</h2>
              <p className="text-sm text-gray-400 mb-4">
                {lead.funnel_stage || 'No stage'}{profileKey ? ` · ${profileKey}` : ''}
              </p>
              <div className="space-y-2 mb-4">
                <div className="flex justify-between text-sm">
                  <span className="text-gray-500">Conversion probability</span>
                  <span className="text-gray-200 font-bold">
                    {score === null ? '—' : `${score}${lead.lead_temperature ? ` (${lead.lead_temperature})` : ''}`}
                  </span>
                </div>
                <div className="w-full bg-gray-800 rounded-full h-1.5">
                  <div
                    className="bg-indigo-500 h-1.5 rounded-full"
                    style={{ width: `${Math.max(0, Math.min(100, score ?? 0))}%` }}
                  ></div>
                </div>
              </div>
              <dl className="space-y-1.5">
                {qualification.map((field) => (
                  <div key={field.key} className="flex justify-between text-sm gap-3">
                    <dt className="text-gray-500">{field.label}</dt>
                    <dd className="text-gray-200 text-right truncate">{String(field.value)}</dd>
                  </div>
                ))}
                {qualification.length === 0 && (
                  <p className="text-xs text-gray-500">No qualification fields captured yet.</p>
                )}
              </dl>
            </>
          )}
        </div>

        <div className="flex-1 bg-gradient-to-b from-[#1a1a2e] to-[#13131a] border border-indigo-900/30 rounded-2xl p-6 shadow-xl flex flex-col">
          <h3 className="text-lg font-bold text-white mb-2 flex items-center gap-2">
            <Cpu className="w-5 h-5 text-indigo-400" />
            Sales Copilot
          </h3>
          <p className="text-sm text-gray-400 mb-6">Derived from the active profile and this lead.</p>
          
          <div className="space-y-4 flex-1">
            {lead && !failed ? (
              <div className="p-4 rounded-xl bg-indigo-950/30 border border-indigo-900/50">
                <p className="text-sm text-indigo-200 leading-relaxed">
                  {events.length
                    ? `${events.length} timeline event${events.length === 1 ? '' : 's'} recorded. `
                    : 'No timeline events recorded yet. '}
                  {nextAction(lead, stages, cardFields)}
                </p>
              </div>
            ) : (
              <p className="text-sm text-gray-500">Nothing to analyse until a lead loads.</p>
            )}
          </div>
        </div>
      </div>

      {/* Right Column: Timeline Feed */}
      <div className="flex-1 flex flex-col bg-[#0a0a0a] rounded-2xl border border-gray-800 shadow-xl overflow-hidden">
        
        {/* Header & Filters */}
        <div className="p-5 border-b border-gray-800 bg-[#0f0f13] sticky top-0 z-10">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-lg font-bold text-white flex items-center gap-2">
              <Filter className="w-5 h-5 text-gray-400" />
              Event Timeline
            </h2>
            <div className="relative">
              <Search className="w-4 h-4 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
              <input type="text" placeholder="Search events..." className="bg-[#15151a] border border-gray-700 text-sm text-white rounded-lg pl-9 pr-4 py-2 focus:outline-none focus:border-indigo-500" />
            </div>
          </div>
          
          <div className="flex gap-2 overflow-x-auto pb-2 scrollbar-hide">
            {['all', 'communications', 'payments', 'system', 'ai'].map((f) => (
              <button
                key={f}
                onClick={() => setFilter(f)}
                className={`px-4 py-1.5 rounded-full text-xs font-medium whitespace-nowrap transition-colors capitalize ${
                  filter === f 
                    ? 'bg-indigo-600 text-white shadow-md' 
                    : 'bg-gray-800 text-gray-400 hover:bg-gray-700 hover:text-white'
                }`}
              >
                {f}
              </button>
            ))}
          </div>
        </div>

        {/* Vertical Feed */}
        <div className="flex-1 overflow-y-auto p-6">
          {filteredEvents.length === 0 ? (
            <p className="text-sm text-gray-500 text-center py-10">No events to show.</p>
          ) : (
          <div className="relative space-y-6 before:absolute before:inset-0 before:ml-5 before:-translate-x-px md:before:mx-auto md:before:translate-x-0 before:h-full before:w-0.5 before:bg-gradient-to-b before:from-transparent before:via-gray-800 before:to-transparent">
            {filteredEvents.map((event) => (
              <div key={event.id} className="relative flex items-center justify-between md:justify-normal md:odd:flex-row-reverse group is-active">
                
                {/* Timeline Icon */}
                <div className={`flex items-center justify-center w-10 h-10 rounded-full border-4 border-[#0a0a0a] shrink-0 md:order-1 md:group-odd:-translate-x-1/2 md:group-even:translate-x-1/2 shadow-xl z-10 ${getEventBg(event.type).split(' ')[0]}`}>
                  {getEventIcon(event.type)}
                </div>
                
                {/* Event Card */}
                <div className={`w-[calc(100%-4rem)] md:w-[calc(50%-2.5rem)] p-4 rounded-xl border ${getEventBg(event.type)}`}>
                  <div className="flex items-center justify-between mb-1">
                    <span className="text-xs font-bold text-gray-400 uppercase tracking-wider">{event.actor}</span>
                    <time className="text-xs text-gray-500 font-mono">
                      {new Date(event.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                    </time>
                  </div>
                  <h4 className="text-sm font-bold text-white mb-1">{event.title}</h4>
                  <p className="text-sm text-gray-300 leading-relaxed">{event.description}</p>
                  
                  {event.amount && (
                    <div className="mt-3 inline-block bg-emerald-500/20 text-emerald-400 text-xs font-bold px-3 py-1.5 rounded-lg border border-emerald-500/30">
                      + ${event.amount.toLocaleString()}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
          )}
        </div>

      </div>
    </div>
  );
}

export default function SalesCopilotPage() {
  return (
    <Suspense fallback={<div className="flex h-screen items-center justify-center text-white">Loading Copilot...</div>}>
      <SalesCopilotContent />
    </Suspense>
  );
}
