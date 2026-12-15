<script lang="ts">
  let {name, size = 18}: {name: string, size?: number} = $props()
  const paths: Record<string,string> = {
    tape:'M3 5h18M3 19h18M4 12h2m3-3v6m3-8v10m3-7v4m3-6v8m3-4h-1',
    lineage:'M6 7v10m12-10v2q0 4-4 4h-4q-4 0-4 4M3 4a3 3 0 1 0 6 0a3 3 0 1 0-6 0M15 4a3 3 0 1 0 6 0a3 3 0 1 0-6 0M3 20a3 3 0 1 0 6 0a3 3 0 1 0-6 0',
    repo:'M3 4h18v16H3zM11 4v16m0-9h10m-5 0v9',
    routing:'M3 17a9 9 0 1 1 18 0M12 6v2m-6 1 1.5 1.5M18 9l-6 7M10 17a2 2 0 1 0 4 0a2 2 0 1 0-4 0',
    inbox:'M2 13l4-9h12l4 9v7H2zM2 13h6l2 3h4l2-3h6',
    folder:'M2 6q0-2 2-2h6l3 3h7q2 0 2 2v9q0 2-2 2H4q-2 0-2-2z',
    console:'M4 5h16v14H4zM7 9l3 3-3 3m6 0h4',
    panel:'M3 4h18v16H3zM9 4v16', plus:'M5 12h14M12 5v14', search:'M17 17l4 4M3 11a8 8 0 1 0 16 0a8 8 0 1 0-16 0',
    moon:'M20 15A9 9 0 0 1 9 3a9.2 9.2 0 1 0 11 12z',
    sun:'M7 12a5 5 0 1 0 10 0a5 5 0 1 0-10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1',
    model:'M12 2l9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10'
  }
</script>
<svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d={paths[name]}/></svg>
