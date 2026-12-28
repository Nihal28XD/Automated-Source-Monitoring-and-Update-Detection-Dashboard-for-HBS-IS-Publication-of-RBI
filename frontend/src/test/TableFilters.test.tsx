import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { TableFilters } from '../components/tables/TableFilters';

describe('TableFilters Component', () => {
  it('renders search input and triggers callbacks', () => {
    const onSearchChange = vi.fn();
    const onSearchSubmit = vi.fn();
    const onClearSearch = vi.fn();

    render(
      <TableFilters
        searchTerm="Inflation"
        onSearchChange={onSearchChange}
        onSearchSubmit={onSearchSubmit}
        onClearSearch={onClearSearch}
        statusFilter="All Statuses"
        onStatusChange={vi.fn()}
        configFilter="All Configurations"
        onConfigChange={vi.fn()}
        activeFilter="All Tables"
        onActiveChange={vi.fn()}
        visibilityFilter="Visible Tables"
        onVisibilityChange={vi.fn()}
        freqFilter="All Frequencies"
        onFreqChange={vi.fn()}
        methodFilter="All Methods"
        onMethodChange={vi.fn()}
        sortBy="table_number"
        onSortChange={vi.fn()}
        sortOrder="asc"
        onSortOrderChange={vi.fn()}
        totalFiltered={12}
        totalOverall={183}
      />
    );

    expect(screen.getByPlaceholderText(/Search tables by number/i)).toHaveValue('Inflation');
    expect(screen.getByText('12')).toBeInTheDocument();
    expect(screen.getByText(/183 total tables/i)).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: /Table Visibility/i })).toHaveValue('Visible Tables');

    const clearBtn = screen.getByRole('button', { name: /^clear$/i });
    fireEvent.click(clearBtn);
    expect(onClearSearch).toHaveBeenCalledTimes(1);
  });

  it('triggers visibility change when changing dropdown option', () => {
    const onVisibilityChange = vi.fn();
    render(
      <TableFilters
        searchTerm=""
        onSearchChange={vi.fn()}
        onSearchSubmit={vi.fn()}
        onClearSearch={vi.fn()}
        statusFilter="All Statuses"
        onStatusChange={vi.fn()}
        configFilter="All Configurations"
        onConfigChange={vi.fn()}
        activeFilter="All Tables"
        onActiveChange={vi.fn()}
        visibilityFilter="Visible Tables"
        onVisibilityChange={onVisibilityChange}
        freqFilter="All Frequencies"
        onFreqChange={vi.fn()}
        methodFilter="All Methods"
        onMethodChange={vi.fn()}
        sortBy="table_number"
        onSortChange={vi.fn()}
        sortOrder="asc"
        onSortOrderChange={vi.fn()}
        totalFiltered={179}
        totalOverall={179}
      />
    );

    const visibilitySelect = screen.getByRole('combobox', { name: /Table Visibility/i });
    fireEvent.change(visibilitySelect, { target: { value: 'Hidden Tables' } });
    expect(onVisibilityChange).toHaveBeenCalledWith('Hidden Tables');
  });
});
