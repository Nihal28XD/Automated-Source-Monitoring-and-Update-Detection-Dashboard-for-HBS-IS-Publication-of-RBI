import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { StatusPill } from '../components/common/StatusPill';

describe('StatusPill Component', () => {
  it('renders CLEAN status badge', () => {
    render(<StatusPill status="CLEAN" />);
    expect(screen.getByText('CLEAN')).toBeInTheDocument();
  });

  it('renders CHANGED status badge', () => {
    render(<StatusPill status="CHANGED" />);
    expect(screen.getByText('CHANGED')).toBeInTheDocument();
  });

  it('renders ERROR status badge', () => {
    render(<StatusPill status="ERROR" />);
    expect(screen.getByText('ERROR')).toBeInTheDocument();
  });

  it('renders Unknown status when status is empty or null', () => {
    render(<StatusPill status={null} />);
    expect(screen.getByText('Unknown')).toBeInTheDocument();
  });

  it('renders NEEDS_REVIEW status badge with warning style', () => {
    const { container } = render(<StatusPill status="NEEDS_REVIEW" />);
    expect(screen.getByText('NEEDS REVIEW')).toBeInTheDocument();
    expect(container.firstChild).toHaveClass('delayed');
  });
});
