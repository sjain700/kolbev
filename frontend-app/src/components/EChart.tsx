import { useEffect, useRef, type CSSProperties } from 'react';
import { init, type ECharts, type EChartsOption } from 'echarts';

export interface EChartProps {
  option: EChartsOption;
  className?: string;
  style?: CSSProperties;
}

export function EChart({ option, className, style }: EChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<ECharts | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const chart = init(container);
    chartRef.current = chart;
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(container);
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    chartRef.current?.setOption(option, { notMerge: true });
  }, [option]);

  return <div ref={containerRef} className={className} style={style} />;
}
