import React from 'react';
import { SourceConfigurationModal } from './SourceConfigurationModal';
import type { TableBrief } from '../../types';

export interface AddTableModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: (addedNext: boolean, message?: string) => void;
  briefTables: TableBrief[];
}

export const AddTableModal: React.FC<AddTableModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  briefTables,
}) => {
  return (
    <SourceConfigurationModal
      isOpen={isOpen}
      onClose={onClose}
      mode="add"
      briefTables={briefTables}
      onSuccess={(addedNext, message) => {
        if (message !== undefined) {
          onSuccess(Boolean(addedNext), message);
        } else {
          onSuccess(Boolean(addedNext));
        }
      }}
    />
  );
};
