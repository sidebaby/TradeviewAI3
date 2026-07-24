"use client";

import {CandlestickSeries, ColorType, createChart, HistogramSeries, UTCTimestamp} from "lightweight-charts";
import {useEffect, useRef} from "react";

export type Bar = {timestamp:string;open:number;high:number;low:number;close:number;volume:number};

export default function MarketChart({bars}:{bars:Bar[]}) {
  const host = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!host.current || !bars.length) return;
    const chart = createChart(host.current, {
      autoSize: true,
      layout: {background: {type: ColorType.Solid, color: "#0d1218"}, textColor: "#8fa1ae"},
      grid: {vertLines: {color: "#17212a"}, horzLines: {color: "#17212a"}},
      rightPriceScale: {borderColor: "#202b36"},
      timeScale: {borderColor: "#202b36", timeVisible: true},
      crosshair: {vertLine: {color: "#536674"}, horzLine: {color: "#536674"}},
    });
    const candles = chart.addSeries(CandlestickSeries, {upColor:"#45d483",downColor:"#ff6b6b",borderVisible:false,wickUpColor:"#45d483",wickDownColor:"#ff6b6b"});
    candles.setData(bars.map(b => ({time:(Date.parse(b.timestamp)/1000) as UTCTimestamp,open:b.open,high:b.high,low:b.low,close:b.close})));
    const volume = chart.addSeries(HistogramSeries, {priceFormat:{type:"volume"},priceScaleId:""});
    volume.priceScale().applyOptions({scaleMargins:{top:.82,bottom:0}});
    volume.setData(bars.map(b => ({time:(Date.parse(b.timestamp)/1000) as UTCTimestamp,value:b.volume,color:b.close>=b.open?"#45d48355":"#ff6b6b55"})));
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [bars]);
  return <div ref={host} className="chart" aria-label="Interactive market chart"/>;
}
