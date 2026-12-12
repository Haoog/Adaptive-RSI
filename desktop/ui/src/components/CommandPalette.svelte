<script lang="ts">
  import { tick } from 'svelte'
  import type { Words } from '../lib/i18n'
  import { search, type Command } from '../lib/stages'
  import Icon from './Icon.svelte'
  let {t, commands}: {t: Words, commands: Command[]} = $props()
  let dialog: HTMLDialogElement, field: HTMLInputElement
  let query = $state(''), index = $state(0)
  let results = $derived(search(commands, query))
  export function toggle() {
    if (dialog.open) { dialog.close(); return }
    if (document.querySelector('dialog[open]')) return
    query = ''
    index = 0
    dialog.showModal()
    field.focus()
  }
  function choose(item: Command) {
    dialog.close()
    item.run()
  }
  function key(event: KeyboardEvent) {
    if (event.isComposing) return
    if (event.key === 'Escape') { event.preventDefault(); dialog.close(); return }
    if (!results.length) return
    if (event.key === 'Enter') { event.preventDefault(); choose(results[index] || results[0]); return }
    if (!['ArrowDown','ArrowUp'].includes(event.key)) return
    event.preventDefault()
    index = (index + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length
    void tick().then(() => dialog.querySelector('[aria-selected=true]')?.scrollIntoView({block:'nearest'}))
  }
</script>
<dialog bind:this={dialog} class="commands glass" aria-label={t.commands}>
  <div class="heading"><Icon name="search"/>
    <input type="search" bind:this={field} bind:value={query} role="combobox" aria-expanded="true"
      aria-controls="results" aria-activedescendant={results.length ? 'command-' + index : undefined}
      aria-label={t.find} placeholder={t.find} oninput={() => index = 0} onkeydown={key}/>
    <button onclick={() => dialog.close()} aria-label={t.close}><kbd>Esc</kbd></button>
  </div>
  <div id="results" role="listbox" aria-label={t.commands}>
    {#each results as item,i}
      <button role="option" aria-selected={index === i} id={'command-' + i} tabindex="-1"
        onclick={() => choose(item)}><span>{item.label}</span><small>{item.group}</small></button>
    {:else}<p>{t.noMatches}</p>{/each}
  </div>
  <small>↑ ↓ &nbsp;{t.navigate}　 ↵ &nbsp;{t.enter}</small>
</dialog>
