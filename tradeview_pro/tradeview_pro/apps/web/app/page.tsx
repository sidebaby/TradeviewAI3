"use client";

import dynamic from "next/dynamic";
import {FormEvent, useEffect, useMemo, useState} from "react";
import {api} from "../lib/api";
import type {Bar} from "../components/MarketChart";

const MarketChart = dynamic(() => import("../components/MarketChart"), {ssr:false});
type User = {id:string;username:string;email:string;tier:string;email_verified:boolean;entitlements:Record<string,unknown>};
type Market = {symbol:string;interval:string;provider:string;fetched_at:string;is_delayed:boolean;license_notice:string;bars:Bar[]};

export default function Home() {
  const [user,setUser]=useState<User|null>(null); const [loading,setLoading]=useState(true);
  useEffect(()=>{api<User>("/auth/me").then(setUser).catch(()=>setUser(null)).finally(()=>setLoading(false))},[]);
  if(loading) return <div className="auth"><div className="muted">Opening research desk…</div></div>;
  if(!user) return <Auth onLogin={setUser}/>;
  return <Dashboard user={user} onLogout={()=>setUser(null)}/>;
}

function Auth({onLogin}:{onLogin:(u:User)=>void}){
  const [mode,setMode]=useState<"login"|"register">("login"); const [error,setError]=useState(""); const [notice,setNotice]=useState("");
  async function submit(e:FormEvent<HTMLFormElement>){e.preventDefault();setError("");const form=new FormData(e.currentTarget);try{
    if(mode==="register"){await api("/auth/register",{method:"POST",body:JSON.stringify({username:form.get("username"),email:form.get("email"),password:form.get("password")})});setNotice("Account created. Verify your email, then sign in.");setMode("login");return}
    const login=await api<{csrf_token:string}>("/auth/login",{method:"POST",body:JSON.stringify({username:form.get("username"),password:form.get("password"),mfa_code:form.get("mfa")||null})});sessionStorage.setItem("csrf",login.csrf_token);onLogin(await api<User>("/auth/me"));
  }catch(err){setError(err instanceof Error?err.message:"Unable to continue")}}
  return <main className="auth"><section className="auth-card"><div className="brand">TradeView <b>Pro</b></div><h1>{mode==="login"?"Welcome back":"Create your research desk"}</h1><p className="muted">Secure charting, simulation, alerts, and explainable AI research.</p><form onSubmit={submit}><input className="input" name="username" placeholder="Username" required/>{mode==="register"&&<input className="input" name="email" type="email" placeholder="Email" required/>}<input className="input" name="password" type="password" placeholder="Password" required/>{mode==="login"&&<input className="input" name="mfa" inputMode="numeric" placeholder="MFA code (if enabled)"/>}{error&&<div className="error">{error}</div>}{notice&&<div className="success">{notice}</div>}<button className="btn primary">{mode==="login"?"Sign in":"Create account"}</button><button className="btn" type="button" onClick={()=>setMode(mode==="login"?"register":"login")}>{mode==="login"?"Need an account?":"Already registered?"}</button></form><div className="disclaimer">No public demo credentials. Passwords, sessions, and paid access are enforced by the server.</div></section></main>
}

function Dashboard({user,onLogout}:{user:User;onLogout:()=>void}){
  const [symbol,setSymbol]=useState("AAPL"),[draft,setDraft]=useState("AAPL"),[interval,setInterval]=useState("1d"),[market,setMarket]=useState<Market|null>(null),[error,setError]=useState("");
  const [question,setQuestion]=useState("Summarize the trend, conflicting evidence, and principal risks."),[answer,setAnswer]=useState(""),[busy,setBusy]=useState(false);
  useEffect(()=>{setError("");api<Market>(`/market/bars?symbol=${encodeURIComponent(symbol)}&interval=${interval}`).then(setMarket).catch(e=>setError(e.message))},[symbol,interval]);
  const stats=useMemo(()=>{if(!market?.bars.length)return null;const bars=market.bars,last=bars[bars.length-1],first=bars[0],change=(last.close/first.open-1)*100;return {last,change,high:Math.max(...bars.map(b=>b.high)),low:Math.min(...bars.map(b=>b.low)),volume:bars.reduce((s,b)=>s+b.volume,0)}},[market]);
  async function ask(){setBusy(true);setAnswer("");try{const result=await api<{summary:string;observations:string[];risks:string[];disclaimer:string}>("/ai/research",{method:"POST",body:JSON.stringify({question,symbol,interval})});const evidence=result.observations.join("\n• ");const risks=result.risks.join("\n• ");setAnswer(`${result.summary}\n\nEvidence\n• ${evidence}\n\nRisks\n• ${risks}\n\n${result.disclaimer}`)}catch(e){setAnswer(e instanceof Error?e.message:"AI unavailable")}finally{setBusy(false)}}
  async function logout(){await api("/auth/logout",{method:"POST"});sessionStorage.removeItem("csrf");onLogout()}
  return <div className="shell"><aside className="sidebar"><div className="brand">TV <span>TradeView</span> <b>Pro</b></div><span className="tier">{user.tier.toUpperCase()}</span><nav className="nav"><button className="active">▦ <span>Chart workspace</span></button><button>◎ <span>Paper portfolio</span></button><button>⌁ <span>Strategy lab</span></button><button>◉ <span>Alert center</span></button><button>◇ <span>Community ideas</span></button><button>⊙ <span>Marketplace</span></button></nav></aside><main className="main"><header className="topbar"><form onSubmit={e=>{e.preventDefault();setSymbol(draft.toUpperCase())}}><input className="input" value={draft} onChange={e=>setDraft(e.target.value)} aria-label="Symbol"/></form><select className="select" value={interval} onChange={e=>setInterval(e.target.value)}><option>5m</option><option>15m</option><option>1h</option><option>1d</option><option>1wk</option></select><span className="muted">{market?.provider}{market?.is_delayed?" · delayed":" · real-time entitlement"}</span><span className="grow"/><span>{user.username}</span><button className="btn" onClick={logout}>Sign out</button></header><div className="content">{error&&<div className="error">{error}</div>}<div className="metrics"><Metric label="Last" value={stats?stats.last.close.toLocaleString():"—"}/><Metric label="Period" value={stats?`${stats.change>=0?"+":""}${stats.change.toFixed(2)}%`:"—"} className={stats&&stats.change>=0?"up":"down"}/><Metric label="High" value={stats?stats.high.toLocaleString():"—"}/><Metric label="Low" value={stats?stats.low.toLocaleString():"—"}/><Metric label="Volume" value={stats?compact(stats.volume):"—"}/></div><div className="workspace"><section className="card"><div className="panel-title"><h2>{symbol} · {interval}</h2><span className="muted">{market?.bars.length??0} verified bars</span></div>{market?.bars.length?<MarketChart bars={market.bars}/>:<div className="empty">Loading licensed market feed…</div>}<div className="disclaimer">{market?.license_notice??"Data source and freshness are always disclosed."}</div></section><aside className="card stack"><div className="panel-title"><h3>Governed research copilot</h3><span className="tier">CITED</span></div><textarea className="textarea" value={question} onChange={e=>setQuestion(e.target.value)} maxLength={2000}/><button className="btn primary" onClick={ask} disabled={busy}>{busy?"Analyzing evidence…":"Research chart"}</button>{answer&&<div className="answer">{answer}</div>}<div className="disclaimer">Structured outputs, server quotas, approved evidence IDs, and financial-risk guardrails are enforced by the API.</div></aside></div></div></main></div>
}

function Metric({label,value,className=""}:{label:string;value:string;className?:string}){return <div className="metric"><small>{label}</small><strong className={className}>{value}</strong></div>}
function compact(value:number){return new Intl.NumberFormat("en",{notation:"compact",maximumFractionDigits:2}).format(value)}
